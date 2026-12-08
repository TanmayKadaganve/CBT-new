import json
from datetime import timedelta
import secrets
from django.db import transaction
from django.views.decorators.cache import never_cache
from django.http import JsonResponse
from django.shortcuts import render, redirect
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST
from .runner import run_code, LANGUAGES
from .judge import judge
from .models import (
    Student, Attempt, Question, Option, Answer, Feedback, CodingQuestion,
    CodingQuestionAssignment, CodeDraft, CodeSubmission,
)


def get_student(request):
    student_id = request.session.get("student_id")
    token = request.session.get("token")
    if not student_id or not token:
        return None
    return Student.objects.filter(id=student_id, is_active=True, active_token=token).first()


def release_student(student):
    student.active_token = ""
    student.save(update_fields=["active_token"])


def pick_exam(student):
    """The exam this student is registered for: the soonest one not yet over."""
    now = timezone.now()
    exams = [e for e in student.exam_set.all() if e.start_time]
    running_or_upcoming = sorted(
        [e for e in exams if e.end_time >= now], key=lambda e: e.start_time
    )
    if running_or_upcoming:
        return running_or_upcoming[0]
    return exams[-1] if exams else None

@never_cache
def login_view(request):
    error = None
    if request.method == "POST":
        usn = request.POST.get("usn", "").strip().upper()
        try:
            dob = parse_date(request.POST.get("dob", ""))
        except ValueError:
            dob = None

        student = None
        if usn and dob:
            student = Student.objects.filter(usn=usn, dob=dob, is_active=True).first()

        if not student:
            error = "Invalid USN or date of birth."
        elif not pick_exam(student):
            error = "You are not registered for any exam. Please contact the coordinator."
        elif student.active_token and request.session.get("token") != student.active_token:
            error = "This USN is already logged in on another computer. Please call the invigilator."
        else:
            old_id = request.session.get("student_id")
            if old_id and old_id != student.id:
                Student.objects.filter(id=old_id).update(active_token="")

            token = secrets.token_hex(16)
            student.active_token = token
            student.last_login_ip = request.META.get("REMOTE_ADDR")
            student.last_login_at = timezone.now()
            student.save(update_fields=["active_token", "last_login_ip", "last_login_at"])

            request.session.flush()
            request.session["student_id"] = student.id
            request.session["token"] = token
            return redirect("instructions")

    return render(request, "portal/login.html", {"error": error})

@never_cache
def instructions(request):
    student = get_student(request)
    if not student:
        return redirect("login")
    exam = pick_exam(student)
    if not exam:
        return redirect("login")

    now = timezone.now()
    seconds_to_start = max(0, int((exam.start_time - now).total_seconds()))
    exam_over = now > exam.end_time
    error = None

    if request.method == "POST":
        if exam_over:
            error = "This exam has ended."
        elif seconds_to_start > 0:
            error = "The exam has not started yet."
        elif not request.POST.get("agree"):
            error = "Please accept the terms to continue."
        else:
            Attempt.objects.get_or_create(student=student, exam=exam)
            return redirect("exam")

    return render(request, "portal/instructions.html", {
        "student": student,
        "exam": exam,
        "seconds_to_start": seconds_to_start,
        "exam_over": exam_over,
        "error": error,
    })


def current_section(exam):
    now = timezone.now()
    return exam.sections.filter(start_time__lte=now, end_time__gt=now).first()


@transaction.atomic
def assigned_coding_questions(attempt, section):
    assignment, _ = CodingQuestionAssignment.objects.get_or_create(
        attempt=attempt,
        section=section,
    )
    assignment = CodingQuestionAssignment.objects.select_for_update().get(pk=assignment.pk)

    pool = list(CodingQuestion.objects.filter(section=section).order_by("order", "id"))
    target_count = min(2, len(pool))
    pool_by_id = {question.id: question for question in pool}

    stale_ids = list(
        assignment.questions.exclude(section=section).values_list("id", flat=True)
    )
    if stale_ids:
        assignment.questions.remove(*stale_ids)

    assigned = list(
        assignment.questions.filter(section=section).order_by("order", "id")
    )
    if len(assigned) > target_count:
        assignment.questions.remove(*(question.id for question in assigned[target_count:]))
        assigned = assigned[:target_count]

    selected_ids = {question.id for question in assigned}
    if len(assigned) < target_count:
        prior_work_ids = list(
            CodeDraft.objects.filter(attempt=attempt, question__section=section)
            .order_by("-updated_at")
            .values_list("question_id", flat=True)
        )
        prior_work_ids += list(
            CodeSubmission.objects.filter(attempt=attempt, question__section=section)
            .order_by("-created_at")
            .values_list("question_id", flat=True)
        )
        preferred = []
        for question_id in prior_work_ids:
            if question_id in pool_by_id and question_id not in selected_ids:
                preferred.append(pool_by_id[question_id])
                selected_ids.add(question_id)
                if len(assigned) + len(preferred) == target_count:
                    break

        remaining_count = target_count - len(assigned) - len(preferred)
        random_questions = []
        if remaining_count:
            random_questions = list(
                CodingQuestion.objects.filter(section=section)
                .exclude(id__in=selected_ids)
                .order_by("?")[:remaining_count]
            )

        additions = preferred + random_questions
        if additions:
            assignment.questions.add(*additions)

    return list(assignment.questions.filter(section=section).order_by("order", "id")[:2])

@never_cache
def exam_page(request):
    student = get_student(request)
    if not student:
        return redirect("login")
    exam = pick_exam(student)
    attempt = Attempt.objects.filter(student=student, exam=exam).first() if exam else None
    if not attempt:
        return redirect("instructions")
    if attempt.submitted_at:
        return redirect("feedback")

    now = timezone.now()
    if now >= exam.end_time:
        attempt.submitted_at = now
        attempt.save()
        return redirect("feedback")

    section = current_section(exam)
    unlock_at = exam.start_time + timedelta(minutes=exam.min_stay_minutes)
    context = {
        "student": student,
        "exam": exam,
        "section": section,
        "seconds_to_submit": max(0, int((unlock_at - now).total_seconds())),
    }

    if not section:
        context["next_section"] = (
            exam.sections.filter(start_time__gt=now).order_by("start_time").first()
        )
        return render(request, "portal/exam.html", context)

    if section.kind == "CODING":
        assigned_questions = assigned_coding_questions(attempt, section)
        drafts = {
            d.question_id: d
            for d in attempt.code_drafts.filter(question__in=assigned_questions)
        }
        coding = []
        for q in assigned_questions:
            d = drafts.get(q.id)
            coding.append({
                "id": q.id,
                "title": q.title,
                "statement": q.statement,
                "input_format": q.input_format,
                "output_format": q.output_format,
                "constraints": q.constraints,
                "sample_input": q.sample_input,
                "sample_output": q.sample_output,
                "marks": q.marks,
                "language": d.language if d else "python",
                "code": d.code if d else "# write your code here\n",
            })
        context["questions"] = coding
        context["languages"] = list(LANGUAGES)
        context["seconds_left"] = int((section.end_time - now).total_seconds())
        return render(request, "portal/coding.html", context)

    questions = section.questions.prefetch_related("options")
    answers = {a.question_id: a for a in attempt.answers.filter(question__in=questions)}
    data = []
    for q in questions:
        a = answers.get(q.id)
        data.append({
            "id": q.id,
            "text": q.text,
            "marks": q.marks,
            "options": [{"id": o.id, "text": o.text} for o in q.options.all()],
            "selected": a.selected_option_id if a else None,
            "review": a.marked_for_review if a else False,
        })

    context["questions"] = data
    context["seconds_left"] = int((section.end_time - now).total_seconds())
    return render(request, "portal/exam.html", context)

@require_POST
def save_answer(request):
    student = get_student(request)
    if not student:
        return JsonResponse({"ok": False, "error": "Not logged in"}, status=403)
    exam = pick_exam(student)
    attempt = Attempt.objects.filter(student=student, exam=exam).first() if exam else None
    if not attempt:
        return JsonResponse({"ok": False, "error": "No attempt"}, status=403)
    if attempt.submitted_at:
        return JsonResponse({"ok": False, "error": "Already submitted"}, status=403)

    section = current_section(exam)
    if not section:
        return JsonResponse({"ok": False, "error": "Section is locked"}, status=403)

    try:
        data = json.loads(request.body)
    except ValueError:
        return JsonResponse({"ok": False, "error": "Bad data"}, status=400)

    question = Question.objects.filter(id=data.get("question_id"), section=section).first()
    if not question:
        return JsonResponse({"ok": False, "error": "Question not in this section"}, status=400)

    option_id = data.get("option_id")
    option = Option.objects.filter(id=option_id, question=question).first() if option_id else None

    Answer.objects.update_or_create(
        attempt=attempt,
        question=question,
        defaults={"selected_option": option, "marked_for_review": bool(data.get("review"))},
    )
    return JsonResponse({"ok": True})


def logout_view(request):
    student = get_student(request)
    if student:
        release_student(student)
    request.session.flush()
    return redirect("login")

@require_POST
def submit_exam(request):
    student = get_student(request)
    if not student:
        return redirect("login")
    exam = pick_exam(student)
    attempt = Attempt.objects.filter(student=student, exam=exam).first() if exam else None
    if not attempt:
        return redirect("instructions")

    if not attempt.submitted_at:
        now = timezone.now()
        unlock_at = exam.start_time + timedelta(minutes=exam.min_stay_minutes)
        if now < unlock_at and now < exam.end_time:
            return redirect("exam")
        attempt.submitted_at = now
        attempt.save()
    return redirect("feedback")


@never_cache
def feedback_page(request):
    student = get_student(request)
    if not student:
        return redirect("login")
    exam = pick_exam(student)
    attempt = Attempt.objects.filter(student=student, exam=exam).first() if exam else None
    if not attempt or not attempt.submitted_at:
        return redirect("exam")
    if Feedback.objects.filter(attempt=attempt).exists():
        return redirect("done")

    error = None
    if request.method == "POST":
        try:
            experience = int(request.POST.get("experience", ""))
            realism = int(request.POST.get("realism", ""))
        except ValueError:
            experience = realism = 0
        if not (1 <= experience <= 5 and 1 <= realism <= 5):
            error = "Please select a rating for both questions."
        else:
            Feedback.objects.create(
                attempt=attempt,
                experience_rating=experience,
                realism_rating=realism,
                comments=request.POST.get("comments", "").strip(),
            )
            return redirect("done")

    return render(request, "portal/feedback.html", {"student": student, "error": error})

@never_cache
def done_page(request):
    student = get_student(request)
    if not student:
        return redirect("login")
    name = student.name
    attempt = (
        Attempt.objects.filter(student=student, feedback__isnull=False)
        .select_related("exam")
        .order_by("-submitted_at", "-id")
        .first()
    )
    exam = attempt.exam if attempt else None
    result_rows = []
    total_score = 0
    max_marks = 0

    if attempt:
        score_labels = [
            "Verbal Ability",
            "Logical Reasoning",
            "Quantitative Aptitude",
            "Programming and Coding",
        ]
        section_scores = {label: 0 for label in score_labels}
        label_by_title = {label.casefold(): label for label in score_labels}
        questions = Question.objects.filter(
            section__exam=exam,
            section__kind="MCQ",
        ).select_related("section")
        answers = {
            answer.question_id: answer
            for answer in Answer.objects.filter(attempt=attempt).select_related("selected_option")
        }

        for question in questions:
            max_marks += question.marks
            section = question.section
            label = (
                "Programming and Coding"
                if section.kind == "CODING"
                else label_by_title.get(section.title.strip().casefold())
            )
            answer = answers.get(question.id)
            if answer and answer.selected_option and answer.selected_option.is_correct:
                total_score += question.marks
                if label:
                    section_scores[label] += question.marks

        assigned_coding_questions = set()
        for assignment in attempt.coding_question_assignments.filter(section__kind="CODING"):
            assigned_coding_questions.update(assignment.questions.all())

        best_code_scores = {}
        for submission in CodeSubmission.objects.filter(
            attempt=attempt,
            question__in=assigned_coding_questions,
        ):
            best_code_scores[submission.question_id] = max(
                best_code_scores.get(submission.question_id, 0), submission.score
            )

        for question in assigned_coding_questions:
            max_marks += question.marks
            earned = best_code_scores.get(question.id, 0)
            section_scores["Programming and Coding"] += earned
            total_score += earned

        result_rows = [(label, section_scores[label]) for label in score_labels]

    release_student(student)
    request.session.flush()
    return render(request, "portal/done.html", {
        "name": name,
        "exam_title": exam.title if exam else "",
        "result_rows": result_rows,
        "total_score": total_score,
        "max_marks": max_marks,
    })

def _coding_request(request):
    """Shared checks for the three coding endpoints.

    Returns (info, None) on success or (None, error_response) on failure.
    """
    def fail(msg, status):
        return None, JsonResponse({"ok": False, "error": msg}, status=status)

    student = get_student(request)
    if not student:
        return fail("Not logged in", 403)
    exam = pick_exam(student)
    attempt = Attempt.objects.filter(student=student, exam=exam).first() if exam else None
    if not attempt:
        return fail("No attempt", 403)
    if attempt.submitted_at:
        return fail("Already submitted", 403)

    section = current_section(exam)
    if not section or section.kind != "CODING":
        return fail("Section is locked", 403)

    try:
        data = json.loads(request.body)
    except ValueError:
        return fail("Bad data", 400)

    assigned_questions = assigned_coding_questions(attempt, section)
    question = CodingQuestion.objects.filter(
        id=data.get("question_id"),
        section=section,
        id__in=[q.id for q in assigned_questions],
    ).first()
    if not question:
        return fail("Question not in this section", 400)

    language = data.get("language", "python")
    if language not in LANGUAGES:
        return fail("Unsupported language", 400)

    code = data.get("code", "")
    if not isinstance(code, str) or len(code) > 50000:
        return fail("Code too long", 400)

    return {"attempt": attempt, "question": question,
            "language": language, "code": code, "data": data}, None


def _save_draft(info):
    CodeDraft.objects.update_or_create(
        attempt=info["attempt"],
        question=info["question"],
        defaults={"language": info["language"], "code": info["code"]},
    )


@require_POST
def save_code(request):
    info, err = _coding_request(request)
    if err:
        return err
    _save_draft(info)
    return JsonResponse({"ok": True})


@require_POST
def code_run(request):
    info, err = _coding_request(request)
    if err:
        return err
    _save_draft(info)

    stdin_text = info["data"].get("stdin")
    if not isinstance(stdin_text, str):
        stdin_text = info["question"].sample_input
    stdin_text = stdin_text[:10000]

    result = run_code(info["language"], info["code"], stdin_text,
                      info["question"].time_limit_seconds)
    return JsonResponse({"ok": True, **result})


@require_POST
def code_submit(request):
    info, err = _coding_request(request)
    if err:
        return err
    _save_draft(info)

    result = judge(info["question"], info["language"], info["code"])
    CodeSubmission.objects.create(
        attempt=info["attempt"],
        question=info["question"],
        language=info["language"],
        code=info["code"],
        verdict=result["verdict"],
        passed=result["passed"],
        total=result["total"],
        score=result["score"],
    )
    return JsonResponse({"ok": True, **result})
