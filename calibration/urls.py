from django.urls import path

from calibration import views


urlpatterns = [
    path("status/", views.status),
    path("healthz/", views.health),
    path(
        "api/<path:path>",
        views.dispatch,
        name="calibration-api",
    ),
]
