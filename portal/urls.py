from django.urls import path
from . import views

urlpatterns = [
    path("", views.login_view, name="login"),
    path("instructions/", views.instructions, name="instructions"),
    path("logout/", views.logout_view, name="logout"),
    path("exam/", views.exam_page, name="exam"),
    path("exam/save/", views.save_answer, name="save_answer"),
    path("exam/submit/", views.submit_exam, name="submit_exam"),
    path("feedback/", views.feedback_page, name="feedback"),
    path("done/", views.done_page, name="done"),
    path("exam/code/save/", views.save_code, name="save_code"),
    path("exam/code/run/", views.code_run, name="code_run"),
    path("exam/code/submit/", views.code_submit, name="code_submit"),
]