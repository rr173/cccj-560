"""Tests for the review (re-check) workflow.

The default run uses five SQLite databases (control, two stations, old and
new review databases).  Set ``CALIBRATION_USE_POSTGRES`` plus the
``CALIBRATION_*_HOST`` variables to run the handover and concurrency cases on
the real PostgreSQL row locks and advisory fences.
"""

import threading

from django.db import connections
from django.test import Client, TestCase, TransactionTestCase

from calibration import review, review_handover, review_routing, routing, service
from calibration.models import (
    ReviewConfig,
    ReviewItem,
    ReviewOutcome,
    ReviewRoute,
)


REVIEW_DATABASES = {"default", "east", "west", "review_old", "review_new"}


class ReviewTestCase(TestCase):
    databases = REVIEW_DATABASES

    def setUp(self):
        super().setUp()
        routing.clear_overrides()
        routing.invalidate_cache()
        review_routing.clear_overrides()
        review_routing.invalidate_cache()
        ReviewRoute.objects.using("default").all().delete()
        for alias in ("review_old", "review_new"):
            ReviewItem.objects.using(alias).all().delete()
            ReviewOutcome.objects.using(alias).all().delete()
            ReviewConfig.objects.using(alias).all().delete()

    def tearDown(self):
        review_routing.clear_overrides()
        review_routing.invalidate_cache()
        routing.clear_overrides()
        routing.invalidate_cache()
        super().tearDown()

    def seed_station(self, station, devices=((1, 10), (2, 20))):
        return service.import_initial(station, devices)


class EnablementTests(ReviewTestCase):
    def test_enable_empty_station_at_zero(self):
        self.seed_station("east")
        report = review.enable_review("east", 0)
        self.assertEqual(report["start_after"], 0)
        # The pre-existing revision 1 is in scope and gets back-filled.
        pending = review.list_pending("east")["items"]
        self.assertEqual([item["revision"] for item in pending], [1])

    def test_enable_after_a_revision_excludes_history(self):
        self.seed_station("east")
        service.commit("east", [(1, 11)], comment="second")
        review.enable_review("east", 1)
        pending = review.list_pending("east")["items"]
        self.assertEqual([item["revision"] for item in pending], [2])

    def test_enable_is_idempotent_with_same_boundary(self):
        self.seed_station("east")
        first = review.enable_review("east", 0)
        second = review.enable_review("east", 0)
        self.assertEqual(first, second)
        self.assertEqual(ReviewConfig.objects.using("review_old").count(), 1)

    def test_enable_unknown_station_rejected(self):
        with self.assertRaises(review.InvalidReviewRequest):
            review.enable_review("north", 0)

    def test_enable_after_unknown_revision_rejected(self):
        self.seed_station("east")
        with self.assertRaises(review.InvalidReviewRequest):
            review.enable_review("east", 99)

    def test_negative_boundary_rejected(self):
        self.seed_station("east")
        with self.assertRaises(review.InvalidReviewRequest):
            review.enable_review("east", -1)

    def test_workflow_disabled_station_has_no_pending(self):
        self.seed_station("east")
        with self.assertRaises(review.ReviewNotEnabled):
            review.list_pending("east")


class RecordingTests(ReviewTestCase):
    def test_each_successful_commit_is_one_item(self):
        self.seed_station("east")
        review.enable_review("east", 0)
        service.commit("east", [(1, 11)])
        service.commit("east", [(2, 22), (1, 12)], comment="group of two")
        items = review.list_pending("east")["items"]
        self.assertEqual([item["revision"] for item in items], [1, 2, 3])

    def test_one_group_submission_is_one_item_not_one_per_device(self):
        self.seed_station("east")
        review.enable_review("east", 0)
        service.commit("east", [(1, 1), (2, 2), (3, 3)])
        items = review.list_pending("east")["items"]
        self.assertEqual(len(items), 2)  # import + one group
        self.assertEqual(len(items[1]["devices"]), 3)

    def test_failed_submission_creates_no_item(self):
        self.seed_station("east")
        review.enable_review("east", 0)
        with self.assertRaises(service.InvalidValue):
            service.commit("east", [(1, "not-a-number")])
        items = review.list_pending("east")["items"]
        self.assertEqual([item["revision"] for item in items], [1])

    def test_snapshot_freezes_values_and_original_comment(self):
        self.seed_station("east")
        review.enable_review("east", 0)
        service.commit("east", [(1, 11), (2, 22)], comment="frozen remark")
        # Move the devices on after the submission; the review item must keep
        # the values and remark as they were at confirmation time.
        service.commit("east", [(1, 999), (2, 888)], comment="later")
        item = review.get_item("east", 2)
        self.assertEqual(item["comment"], "frozen remark")
        self.assertEqual(
            {d["device"]: d["value"] for d in item["devices"]},
            {1: 11, 2: 22},
        )
        current = service.read_group("east")
        self.assertEqual(current["devices"][0]["value"], 999)

    def test_revisions_at_or_before_boundary_never_appear(self):
        self.seed_station("east")  # rev 1
        service.commit("east", [(1, 11)])  # rev 2
        service.commit("east", [(1, 12)])  # rev 3
        review.enable_review("east", 2)
        self.assertEqual(
            [item["revision"] for item in review.list_pending("east")["items"]],
            [3],
        )


class ClaimAndCloseTests(ReviewTestCase):
    def _enabled_station_with_items(self, station="east", count=3):
        self.seed_station(station)
        review.enable_review(station, 0)
        for index in range(1, count):
            service.commit(station, [(1, 100 + index)], comment=f"c{index}")
        return count

    def test_claim_returns_token_and_whole_group(self):
        self._enabled_station_with_items()
        claimed = review.claim("east", 1)
        self.assertEqual(claimed["station"], "east")
        self.assertEqual(claimed["revision"], 1)
        self.assertEqual(claimed["state"], "claimed")
        self.assertTrue(claimed["token"])
        self.assertEqual(
            {d["device"]: d["value"] for d in claimed["devices"]},
            {1: 10, 2: 20},
        )
        # A claimed item leaves the pending list.
        self.assertEqual(
            [item["revision"] for item in review.list_pending("east")["items"]],
            [2, 3],
        )

    def test_claim_unknown_item_is_404_shape(self):
        self._enabled_station_with_items()
        with self.assertRaises(review.UnknownReviewItem):
            review.claim("east", 99)

    def test_cannot_claim_twice(self):
        self._enabled_station_with_items()
        review.claim("east", 1)
        with self.assertRaises(review.ReviewConflict):
            review.claim("east", 1)

    def test_closed_item_cannot_be_claimed(self):
        self._enabled_station_with_items()
        token = review.claim("east", 1)["token"]
        review.close("east", 1, token, "approved", "fine")
        with self.assertRaises(review.ReviewConflict):
            review.claim("east", 1)

    def test_close_without_token_rejected(self):
        self._enabled_station_with_items()
        review.claim("east", 1)
        with self.assertRaises(review.InvalidReviewToken):
            review.close("east", 1, "", "approved")

    def test_close_with_wrong_token_rejected(self):
        self._enabled_station_with_items()
        review.claim("east", 1)
        with self.assertRaises(review.InvalidReviewToken):
            review.close("east", 1, "not-the-token", "approved")

    def test_approve_and_return_and_lookup(self):
        self._enabled_station_with_items()
        token1 = review.claim("east", 1)["token"]
        result = review.close("east", 1, token1, "approved", "all good")
        self.assertFalse(result["replayed"])
        self.assertEqual(result["verdict"], "approved")
        looked_up = review.get_item("east", 1)
        self.assertEqual(looked_up["state"], "closed")
        self.assertEqual(looked_up["verdict"], "approved")
        self.assertEqual(looked_up["remark"], "all good")

        token2 = review.claim("east", 2)["token"]
        review.close("east", 2, token2, "returned", "redo please")
        looked_up = review.get_item("east", 2)
        self.assertEqual(looked_up["verdict"], "returned")
        self.assertEqual(looked_up["remark"], "redo please")

    def test_invalid_verdict_rejected(self):
        self._enabled_station_with_items()
        token = review.claim("east", 1)["token"]
        with self.assertRaises(review.InvalidReviewRequest):
            review.close("east", 1, token, "maybe")

    def test_replay_same_conclusion_returns_original_without_new_row(self):
        self._enabled_station_with_items()
        token = review.claim("east", 1)["token"]
        first = review.close("east", 1, token, "approved", "same remark")
        before = ReviewOutcome.objects.using("review_old").count()
        replay = review.close("east", 1, token, "approved", "same remark")
        after = ReviewOutcome.objects.using("review_old").count()
        self.assertEqual(before, after)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["closed_at"], first["closed_at"])
        self.assertEqual(replay["verdict"], first["verdict"])

    def test_different_conclusion_after_close_rejected(self):
        self._enabled_station_with_items()
        token = review.claim("east", 1)["token"]
        review.close("east", 1, token, "approved", "first")
        with self.assertRaises(review.ReviewConflict):
            review.close("east", 1, token, "returned", "changed mind")
        with self.assertRaises(review.ReviewConflict):
            review.close("east", 1, token, "approved", "different remark")
        # The original verdict stands.
        self.assertEqual(review.get_item("east", 1)["verdict"], "approved")

    def test_two_stations_same_number_are_distinct(self):
        self.seed_station("east", ((1, 10),))
        self.seed_station("west", ((1, 99),))
        review.enable_review("east", 0)
        review.enable_review("west", 0)
        east_claim = review.claim("east", 1)
        west_claim = review.claim("west", 1)
        self.assertNotEqual(east_claim["token"], west_claim["token"])
        # Different frozen values under the same station-local number.
        self.assertEqual(east_claim["devices"][0]["value"], 10)
        self.assertEqual(west_claim["devices"][0]["value"], 99)
        # A token from one station must never work on the other.
        with self.assertRaises(review.InvalidReviewToken):
            review.close("west", 1, east_claim["token"], "approved")
        review.close("east", 1, east_claim["token"], "approved")
        review.close("west", 1, west_claim["token"], "approved")

    def test_pending_covers_both_stations(self):
        self.seed_station("east")
        self.seed_station("west", ((1, 1),))
        review.enable_review("east", 0)
        review.enable_review("west", 0)
        stations = {(item["station"], item["revision"])
                    for item in review.list_pending()["items"]}
        self.assertEqual(stations, {("east", 1), ("west", 1)})


class ReconciliationTests(ReviewTestCase):
    def test_backfill_after_missed_recording(self):
        self.seed_station("east")
        review.enable_review("east", 0)
        service.commit("east", [(1, 11)])
        service.commit("east", [(1, 12)])
        # Simulate the review database having lost/missed the middle item:
        # reconciliation must recreate every gap from station history without
        # touching existing items.
        token = review.claim("east", 1)["token"]
        ReviewItem.objects.using("review_old").filter(
            station="east", number=2
        ).delete()
        created = review.reconcile("east")
        self.assertEqual(created, 1)
        # The claimed item kept its token and state; the gap is pending again.
        item1 = review.get_item("east", 1)
        self.assertEqual(item1["state"], "claimed")
        row1 = ReviewItem.objects.using("review_old").get(station="east", number=1)
        self.assertEqual(row1.token, token)
        self.assertEqual(
            ReviewItem.objects.using("review_old").get(station="east", number=2).state,
            "pending",
        )

    def test_record_revision_swallows_outage_and_reconcile_repairs(self):
        self.seed_station("east")
        review.enable_review("east", 0)
        # Point routing at a non-configured alias to emulate an outage:
        # recording must not invalidate the committed calibration.
        review_routing.set_override("east", "review_old")
        original = review.record_revision
        calls = {"n": 0}

        def broken(station, number):  # pragma: no cover - exercised below
            calls["n"] += 1
            return None

        review.record_revision = broken
        try:
            number = service.commit("east", [(1, 42)])
        finally:
            review.record_revision = original
        self.assertEqual(calls["n"], 1)
        # Nothing was recorded while "outage" lasted; reconcile repairs it.
        self.assertFalse(
            ReviewItem.objects.using("review_old")
            .filter(station="east", number=number)
            .exists()
        )
        self.assertEqual(review.reconcile("east"), 1)
        self.assertTrue(
            ReviewItem.objects.using("review_old")
            .filter(station="east", number=number)
            .exists()
        )


class ReviewHandoverTests(ReviewTestCase):
    def _workload(self):
        self.seed_station("east", ((1, 10), (2, 20)))
        self.seed_station("west", ((1, 7),))
        review.enable_review("east", 0, database="review_old")
        review.enable_review("west", 0, database="review_old")
        service.commit("east", [(1, 11)], comment="east c2")
        service.commit("west", [(1, 8)], comment="west c2")
        # One item claimed by the old team (carries a live token).
        self.old_token = review.claim("east", 1)["token"]
        # One item closed before the handover (must stay replayable).
        west_token = review.claim("west", 1)["token"]
        review.close("west", 1, west_token, "approved", "pre-handover verdict")

    def test_handover_copies_states_tokens_and_outcomes(self):
        self._workload()
        report = review_handover.start_review_handover("east", "review_new")
        self.assertTrue(report["safe_to_shutdown"])
        self.assertEqual(review_routing.route_for("east"), "review_new")
        # Pending and claimed items arrive with their state and token.
        claimed = review.get_item("east", 1)
        self.assertEqual(claimed["state"], "claimed")
        row = ReviewItem.objects.using("review_new").get(station="east", number=1)
        self.assertEqual(row.token, self.old_token)
        pending = [item["revision"] for item in review.list_pending("east")["items"]]
        self.assertEqual(pending, [2])

    def test_old_token_closes_after_handover_and_item_not_reclaimable(self):
        self._workload()
        review_handover.start_review_handover("east", "review_new")
        # The old team's credential still settles the work on the new DB.
        result = review.close("east", 1, self.old_token, "returned", "post-cutover")
        self.assertEqual(result["verdict"], "returned")
        # The same item can never be claimed by the new team.
        with self.assertRaises(review.ReviewConflict):
            review.claim("east", 1)

    def test_pre_handover_conclusion_replays_on_new_database(self):
        self._workload()
        west_token = (
            ReviewItem.objects.using("review_old")
            .get(station="west", number=1)
            .token
        )
        review_handover.start_review_handover("west", "review_new")
        replay = review.close(
            "west", 1, west_token, "approved", "pre-handover verdict"
        )
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["verdict"], "approved")
        # A different request against the closed item is still rejected.
        with self.assertRaises(review.ReviewConflict):
            review.close("west", 1, west_token, "returned", "pre-handover verdict")

    def test_handover_backfills_calibrations_confirmed_during_window(self):
        self._workload()
        # Emulate the copy window: an item exists only in the station history,
        # not yet in either review database, exactly like a revision confirmed
        # between the source read and the route switch.
        number = service.commit("east", [(2, 33)], comment="in-flight")
        ReviewItem.objects.using("review_old").filter(
            station="east", number=number
        ).delete()
        review_handover.start_review_handover("east", "review_new")
        pending = [item["revision"] for item in review.list_pending("east")["items"]]
        self.assertIn(number, pending)

    def test_handover_is_idempotent_on_retry(self):
        self._workload()
        first = review_handover.start_review_handover("east", "review_new")
        # A second run against the same target must not duplicate rows.
        review_routing.set_override("east", "review_old")
        review_routing.mark_route("east", "review_old", state="normal")
        second = review_handover.start_review_handover("east", "review_new")
        self.assertEqual(
            second["copy"]["items_already_present"],
            first["copy"]["items_copied"] + first["copy"]["gap_items_backfilled"],
        )
        self.assertEqual(
            ReviewItem.objects.using("review_new").filter(station="east").count(),
            ReviewItem.objects.using("review_old").filter(station="east").count(),
        )

    def test_route_survives_cache_reload_like_a_fresh_process(self):
        self._workload()
        review_handover.start_review_handover("east", "review_new")
        review_routing.clear_overrides()
        review_routing.invalidate_cache()
        self.assertEqual(review_routing.route_for("east"), "review_new")
        self.assertEqual(review.get_item("east", 1)["state"], "claimed")


class ReviewConcurrencyTests(TransactionTestCase):
    """Real threads; the in-process lock (and PG row locks) pick one winner."""

    databases = REVIEW_DATABASES

    def setUp(self):
        super().setUp()
        routing.clear_overrides()
        routing.invalidate_cache()
        review_routing.clear_overrides()
        review_routing.invalidate_cache()
        ReviewRoute.objects.using("default").all().delete()
        for alias in ("review_old", "review_new"):
            ReviewItem.objects.using(alias).all().delete()
            ReviewOutcome.objects.using(alias).all().delete()
            ReviewConfig.objects.using(alias).all().delete()
        service.import_initial("east", [(1, 1)])
        review.enable_review("east", 0)

    def tearDown(self):
        review_routing.clear_overrides()
        review_routing.invalidate_cache()
        super().tearDown()

    def test_concurrent_claims_have_one_winner(self):
        winners = []
        conflicts = []
        barrier = threading.Barrier(5)

        def worker():
            barrier.wait()
            try:
                winners.append(review.claim("east", 1))
            except review.ReviewConflict:
                conflicts.append(1)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(conflicts), 4)
        self.assertEqual(
            ReviewItem.objects.using("review_old").get(station="east", number=1).state,
            "claimed",
        )


def _postgres_available():
    import os

    if not os.environ.get("CALIBRATION_USE_POSTGRES"):
        return False
    from django.db import connections

    try:
        for alias in ("default", "east", "west", "review_old", "review_new"):
            connections[alias].ensure_connection()
    except Exception:
        return False
    return True


class RequirementSpotCheckTests(ReviewTestCase):
    """Requirement nuances that deserve their own explicit test."""

    def test_enable_empty_station_then_first_revision_is_reviewed(self):
        # Enable on a station with no revisions at boundary 0.
        review.enable_review("east", 0, database="review_old")
        self.assertEqual(review.list_pending("east")["count"], 0)
        service.import_initial("east", [(1, 5)], comment="first ever")
        self.assertEqual(
            [item["revision"] for item in review.list_pending("east")["items"]],
            [1],
        )

    def test_query_time_state_is_stable_while_item_later_changes(self):
        self.seed_station("east")
        review.enable_review("east", 0, database="review_old")
        pending = review.list_pending("east")["items"]
        self.assertEqual(pending[0]["state"], "pending")  # state at query time
        review.claim("east", 1)
        self.assertEqual(review.get_item("east", 1)["state"], "claimed")
        # The claimed item no longer appears in pending lists.
        self.assertEqual(review.list_pending("east")["count"], 0)

    def test_claimed_item_never_expires_and_cannot_be_reclaimed(self):
        self.seed_station("east")
        review.enable_review("east", 0, database="review_old")
        claim = review.claim("east", 1)
        with self.assertRaises(review.ReviewConflict):
            review.claim("east", 1)
        # Still settleable with its token much later (no TTL).
        result = review.close("east", 1, claim["token"], "approved", "late")
        self.assertEqual(result["verdict"], "approved")

    def test_reenable_boundary_change_refused_with_items(self):
        self.seed_station("east")
        review.enable_review("east", 0, database="review_old")
        with self.assertRaises(review.ReviewAlreadyEnabled):
            review.enable_review("east", 1, database="review_old")

    def test_closed_detail_carries_verdict_and_unknown_item_is_404_shaped(self):
        self.seed_station("east")
        review.enable_review("east", 0, database="review_old")
        token = review.claim("east", 1)["token"]
        review.close("east", 1, token, "returned", "note")
        detail = review.get_item("east", 1)
        self.assertEqual(detail["verdict"], "returned")
        self.assertEqual(detail["remark"], "note")
        with self.assertRaises(review.UnknownReviewItem):
            review.get_item("east", 99)


class PostgresReviewTests(TransactionTestCase):
    """Handover and fence behaviour on real PostgreSQL servers."""

    databases = REVIEW_DATABASES

    def setUp(self):
        super().setUp()
        if not _postgres_available():  # pragma: no cover
            self.skipTest("PostgreSQL acceptance databases are not configured")
        routing.clear_overrides()
        routing.invalidate_cache()
        review_routing.clear_overrides()
        review_routing.invalidate_cache()
        ReviewRoute.objects.using("default").all().delete()
        for alias in ("review_old", "review_new"):
            ReviewItem.objects.using(alias).all().delete()
            ReviewOutcome.objects.using(alias).all().delete()
            ReviewConfig.objects.using(alias).all().delete()

    def tearDown(self):
        review_routing.clear_overrides()
        review_routing.invalidate_cache()
        routing.clear_overrides()
        routing.invalidate_cache()
        super().tearDown()

    def test_handover_under_concurrent_review_operations(self):
        import time

        service.import_initial("east", [(1, 0), (2, 0)])
        review.enable_review("east", 0, database="review_old")
        for index in range(1, 6):
            service.commit("east", [(1, index)], comment=f"c{index}")

        stop = threading.Event()
        errors = []

        def reviewer():
            try:
                while not stop.is_set():
                    try:
                        pending = review.list_pending("east")["items"]
                        if not pending:
                            time.sleep(0.01)
                            continue
                        number = pending[0]["revision"]
                        try:
                            claim = review.claim("east", number)
                        except review.ReviewConflict:
                            continue
                        review.close(
                            "east", number, claim["token"], "approved", "concurrent"
                        )
                    except Exception as exc:  # noqa: BLE001 - diagnostic
                        errors.append(exc)
                        return
            finally:
                # Thread-local Django connections would otherwise keep a
                # PostgreSQL session open and block test-database teardown.
                connections.close_all()

        thread = threading.Thread(target=reviewer)
        thread.start()
        time.sleep(0.1)
        report = review_handover.start_review_handover("east", "review_new")
        time.sleep(0.1)
        stop.set()
        thread.join(timeout=30)
        self.assertFalse(errors, errors)
        self.assertTrue(report["safe_to_shutdown"])

        # Every confirmed revision has an item on the new database; states are
        # internally consistent (no item is both pending and closed).
        items = list(ReviewItem.objects.using("review_new").filter(station="east"))
        self.assertEqual(len(items), 6)
        for item in items:
            if item.state == ReviewItem.STATE_CLOSED:
                outcome = ReviewOutcome.objects.using("review_new").get(
                    station="east", number=item.number
                )
                self.assertEqual(outcome.token, item.token)
            else:
                self.assertFalse(
                    ReviewOutcome.objects.using("review_new")
                    .filter(station="east", number=item.number)
                    .exists()
                )

    def test_postgres_row_lock_serialises_claims(self):
        service.import_initial("east", [(1, 1)])
        review.enable_review("east", 0, database="review_old")
        winners, conflicts = [], []
        barrier = threading.Barrier(4)

        def worker():
            barrier.wait()
            try:
                winners.append(review.claim("east", 1))
            except review.ReviewConflict:
                conflicts.append(1)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual((len(winners), len(conflicts)), (1, 3))


class ReviewHttpTests(ReviewTestCase):
    """The full review contract over the JSON HTTP API."""

    def setUp(self):
        super().setUp()
        self.http = Client()

    def post(self, path, body):
        return self.http.post(
            path, data=__import__("json").dumps(body),
            content_type="application/json",
        )

    def test_review_lifecycle_over_http(self):
        self.seed_station("east")
        # Enable at 0: revision 1 is immediately pending.
        response = self.post(
            "/calibration/api/reviews/enable/",
            {"station": "east", "start_after": 0, "database": "review_old"},
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["start_after"], 0)

        response = self.http.get("/calibration/api/reviews/pending/east/")
        self.assertEqual(response.status_code, 200)
        items = response.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["revision"], 1)

        # A new confirmed calibration appears as exactly one more work item.
        response = self.post(
            "/calibration/api/stations/east/calibrations/",
            {"devices": {"1": 11, "2": 21}, "comment": "http group"},
        )
        self.assertEqual(response.status_code, 201)
        response = self.http.get("/calibration/api/reviews/pending/")
        numbers = {(i["station"], i["revision"]) for i in response.json()["items"]}
        self.assertEqual(numbers, {("east", 1), ("east", 2)})

        # Claim returns a credential and the group as it was submitted.
        response = self.post(
            "/calibration/api/reviews/east/1/claim/", {}
        )
        self.assertEqual(response.status_code, 201, response.content)
        claim = response.json()
        self.assertTrue(claim["token"])
        self.assertEqual(
            {d["device"]: d["value"] for d in claim["devices"]},
            {1: 10, 2: 20},
        )

        # Concurrent claim over the API gets an explicit 409.
        response = self.post("/calibration/api/reviews/east/1/claim/", {})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "review_conflict")

        # Missing/wrong credential is rejected.
        response = self.post(
            "/calibration/api/reviews/east/1/close/",
            {"token": "", "verdict": "approved"},
        )
        self.assertEqual(response.status_code, 403)
        response = self.post(
            "/calibration/api/reviews/east/1/close/",
            {"token": "wrong", "verdict": "approved"},
        )
        self.assertEqual(response.status_code, 403)

        # Close with the real credential.
        response = self.post(
            "/calibration/api/reviews/east/1/close/",
            {"token": claim["token"], "verdict": "approved", "remark": "ok"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        closed = response.json()
        self.assertEqual(closed["verdict"], "approved")

        # Re-send the identical request: original result, no new outcome.
        replay = self.post(
            "/calibration/api/reviews/east/1/close/",
            {"token": claim["token"], "verdict": "approved", "remark": "ok"},
        )
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(replay.json()["closed_at"], closed["closed_at"])

        # A different conclusion against the closed item is rejected.
        response = self.post(
            "/calibration/api/reviews/east/1/close/",
            {"token": claim["token"], "verdict": "returned", "remark": "ok"},
        )
        self.assertEqual(response.status_code, 409)

        # Look the conclusion back up by station and revision.
        response = self.http.get("/calibration/api/reviews/east/1/")
        body = response.json()
        self.assertEqual(body["state"], "closed")
        self.assertEqual(body["verdict"], "approved")
        self.assertEqual(body["remark"], "ok")

        # Return verdict works too, and closed/claimed items leave the list.
        claim2 = self.post("/calibration/api/reviews/east/2/claim/", {}).json()
        response = self.post(
            "/calibration/api/reviews/east/2/close/",
            {"token": claim2["token"], "verdict": "returned", "remark": "redo"},
        )
        self.assertEqual(response.json()["verdict"], "returned")
        self.assertEqual(
            self.http.get("/calibration/api/reviews/pending/east/").json()["items"],
            [],
        )

    def test_http_handover_and_route_reload(self):
        self.seed_station("east")
        self.post(
            "/calibration/api/reviews/enable/",
            {"station": "east", "start_after": 0, "database": "review_old"},
        )
        claim = self.post(
            "/calibration/api/reviews/east/1/claim/", {}
        ).json()

        response = self.post(
            "/calibration/api/reviews/handover/start/east/",
            {"target": "review_new"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["safe_to_shutdown"])

        # Reload routing like a fresh process would.
        response = self.post("/calibration/api/reviews/routes/reload/", {})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["routes"]["east"], "review_new")

        # The old token still settles the work on the new database.
        response = self.post(
            "/calibration/api/reviews/east/1/close/",
            {"token": claim["token"], "verdict": "approved", "remark": "after move"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["verdict"], "approved")

        # Status endpoint reports the new database.
        response = self.http.get("/calibration/api/reviews/status/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["enabled"]["east"]["database"], "review_new")

    def test_http_unknown_and_disabled_shapes(self):
        self.seed_station("east")
        # Disabled station: pending and claim are 404s.
        response = self.http.get("/calibration/api/reviews/pending/east/")
        self.assertEqual(response.status_code, 404)
        response = self.post("/calibration/api/reviews/east/1/claim/", {})
        self.assertEqual(response.status_code, 404)
        # Enable then look up a nonexistent item.
        self.post(
            "/calibration/api/reviews/enable/",
            {"station": "east", "start_after": 0, "database": "review_old"},
        )
        response = self.http.get("/calibration/api/reviews/east/99/")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "unknown_review_item")
        # Malformed verdict is a 400.
        token = self.post(
            "/calibration/api/reviews/east/1/claim/", {}
        ).json()["token"]
        response = self.post(
            "/calibration/api/reviews/east/1/close/",
            {"token": token, "verdict": "hmm"},
        )
        self.assertEqual(response.status_code, 400)
