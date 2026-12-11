from django.urls import include, path


urlpatterns = [
    path("calibration/", include("calibration.urls")),
]
