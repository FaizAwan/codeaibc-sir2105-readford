from django.urls import path

from . import views

urlpatterns = [
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("password/", views.password_view, name="password"),
]
urlpatterns += [path("admin-login/", views.admin_login_view, name="admin_login")]