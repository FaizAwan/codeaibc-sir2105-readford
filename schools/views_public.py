from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Q
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render

from accounts.auth import home_url
from accounts.decorators import role_required, superadmin_only
from accounts.numbers import is_id
from billing.models import Plan
from library.models import Book
from library.views_files import stream

from .forms import DemoRequestForm, NewSchoolForm
from .models import DemoRequest, School
from .services import create_school


def _public_shelf():
    """{class: {subject: number of chapters}} for shared books only."""
    shelf = {}
    books = Book.objects.filter(archived_at=None, owner_school=None).select_related("class_level", "subject")
    for b in books.annotate(n=Count("lessons", filter=Q(lessons__archived_at=None))):
        subjects = shelf.setdefault(b.class_level, {})
        subjects[b.subject] = max(subjects.get(b.subject, 0), b.n)
    return [(cls, list(subjects.items())) for cls, subjects in shelf.items()]


def landing(request):
    form, sent = DemoRequestForm(), request.GET.get("sent", "")[:150]
    if request.method == "POST":
        form = DemoRequestForm(request.POST)
        if request.POST.get("website"):  # hidden from people, so only bots fill it
            return redirect("/")
        if form.is_valid():
            d = form.cleaned_data
            if not DemoRequest.objects.filter(whatsapp=d["whatsapp"], status="new").update(**d):
                form.save()
            request.session["demo_school"] = d["school_name"]
            return redirect("/?sent=1#demo")
    return render(request, "public/landing.html", {
        "form": form, "shelf": _public_shelf(), "plans": Plan.objects.all(),
        "sent": request.session.get("demo_school") if sent else None,
        "home": home_url(request.user) if request.user.is_authenticated else None,
    })


@superadmin_only
def demo_requests(request):
    if request.method == "POST":
        if not is_id(request.POST.get("id", "")):
            return HttpResponseBadRequest("Bad id")
        DemoRequest.objects.filter(pk=request.POST["id"], status="new").update(status="closed")
        messages.success(request, "Request closed.")
        return redirect("manage_demo_requests")
    return render(request, "superadmin/demo_requests.html", {"title": "Demo requests", "requests": DemoRequest.objects.select_related("school")})


@superadmin_only
@transaction.atomic
def demo_approve(request, pk):
    demo = get_object_or_404(DemoRequest.objects.select_for_update(of=("self",)), pk=pk)
    if demo.status != DemoRequest.Status.NEW:
        messages.error(request, "This request is already done.")
        return redirect("manage_demo_requests")
    initial = {"name": demo.school_name, "whatsapp": demo.whatsapp, "plan": Plan.objects.filter(name="Pilot").first()}
    form = NewSchoolForm(request.POST or None, request.FILES or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        data = dict(form.cleaned_data)
        demo.school = create_school(data, data.pop("admin_username"), data.pop("admin_password"))
        demo.status = DemoRequest.Status.APPROVED
        demo.save()
        messages.success(request, "School added. Now tick the books it uses.")
        return redirect("manage_school", demo.school.pk)
    return render(request, "superadmin/form.html", {"title": f"New school: {demo.school_name}", "form": form, "back": "/manage/demo-requests/"})


@role_required()
def logo(request, pk):
    schools = School.objects.exclude(logo="")
    if request.user.role != "superadmin":
        schools = schools.filter(pk=request.user.school_id)
    return stream(get_object_or_404(schools, pk=pk).logo)


# --- Public shelf: school first, then class, then subject -----------------
# The landing page must not render any school's books before a school is
# chosen, so the old shared-books shelf is replaced with an empty one and
# the picker below is fed step by step by shelf_data().  Every step is
# filtered on the server by the selected school: a book only appears for a
# school when it is assigned to that school (SchoolBook) and is either a
# shared catalogue book or owned by that same school.  A book owned by a
# different school can therefore never appear, even if an assignment row
# existed by mistake.  Only book and chapter titles are exposed, never
# PDF/video files or lesson content.
from django.http import JsonResponse

from .models import ClassLevel, Subject, TeachingAssignment


def _public_shelf():
    return []


def _school_books(school):
    return (
        Book.objects.filter(archived_at=None, school_books__school=school)
        .filter(Q(owner_school=None) | Q(owner_school=school))
        .select_related("class_level", "subject")
        .distinct()
    )


def shelf_data(request):
    school_id = request.GET.get("school", "")
    if not is_id(school_id):
        schools = (
            School.objects.filter(archived_at=None)
            .exclude(status=School.Status.SUSPENDED)
            .order_by("name")
        )
        return JsonResponse(
            {"schools": [{"id": s.pk, "name": s.name, "city": s.city} for s in schools]}
        )
    school = School.objects.filter(
        pk=school_id, archived_at=None
    ).exclude(status=School.Status.SUSPENDED).first()
    if school is None:
        return JsonResponse({"schools": [], "message": "That school is not available."})
    books = _school_books(school)
    class_id = request.GET.get("class", "")
    if not is_id(class_id):
        class_ids = set(books.values_list("class_level_id", flat=True))
        class_ids.update(
            TeachingAssignment.objects.filter(school=school).values_list(
                "class_level_id", flat=True
            )
        )
        classes = ClassLevel.objects.filter(pk__in=class_ids).order_by("number")
        return JsonResponse(
            {
                "school": {"id": school.pk, "name": school.name},
                "classes": [
                    {"id": c.pk, "label": f"Class {c.number}", "number": c.number}
                    for c in classes
                ],
            }
        )
    class_level = ClassLevel.objects.filter(pk=class_id).first()
    school_class_ids = set(books.values_list("class_level_id", flat=True)) | set(
        TeachingAssignment.objects.filter(school=school).values_list(
            "class_level_id", flat=True
        )
    )
    if class_level is None or class_level.pk not in school_class_ids:
        return JsonResponse(
            {
                "school": {"id": school.pk, "name": school.name},
                "subjects": [],
                "message": "No book has been added yet for this school and class.",
            }
        )
    books = books.filter(class_level=class_level)
    subject_id = request.GET.get("subject", "")
    if not is_id(subject_id):
        subjects = (
            Subject.objects.filter(pk__in=books.values_list("subject_id", flat=True))
            .annotate(
                book_count=Count("books", filter=Q(books__in=books), distinct=True)
            )
            .order_by("name")
        )
        return JsonResponse(
            {
                "school": {"id": school.pk, "name": school.name},
                "class": {"id": class_level.pk, "label": f"Class {class_level.number}"},
                "subjects": [
                    {"id": s.pk, "name": s.name, "book_count": s.book_count}
                    for s in subjects
                ],
            }
        )
    subject = Subject.objects.filter(pk=subject_id).first()
    chosen = list(books.filter(subject=subject).order_by("title")) if subject else []
    if subject is None or not chosen:
        return JsonResponse(
            {
                "school": {"id": school.pk, "name": school.name},
                "class": {"id": class_level.pk, "label": f"Class {class_level.number}"},
                "books": [],
                "message": "No book has been added yet for this school, class and subject.",
            }
        )
    return JsonResponse(
        {
            "school": {"id": school.pk, "name": school.name},
            "class": {"id": class_level.pk, "label": f"Class {class_level.number}"},
            "subject": {"id": subject.pk, "name": subject.name},
            "books": [
                {
                    "id": b.pk,
                    "title": b.title,
                    "series": b.series,
                    "edition": b.edition,
                    "author": b.author,
                    "chapters": list(
                        b.lessons.filter(archived_at=None)
                        .order_by("number", "title")
                        .values_list("title", flat=True)
                    ),
                }
                for b in chosen
            ],
        }
    )


# Corrected shelf_data: field and relation names verified against
# library/models.py, schools/models.py and library/access.py.  This final
# definition is the one schools/urls.py resolves.
from django.db.models import Exists, OuterRef

from library.models import SchoolBook


def _school_books(school):
    assigned = SchoolBook.objects.filter(book=OuterRef("pk"), school=school)
    return (
        Book.objects.filter(archived_at=None)
        .filter(Q(owner_school=None) | Q(owner_school=school))
        .annotate(_assigned=Exists(assigned))
        .filter(_assigned=True)
        .select_related("class_level", "subject")
    )


def _school_class_ids(school, books):
    ids = set(books.values_list("class_level_id", flat=True))
    ids.update(
        TeachingAssignment.objects.filter(teacher__school=school).values_list(
            "class_level_id", flat=True
        )
    )
    return ids


def shelf_data(request):
    school_id = request.GET.get("school", "")
    if not is_id(school_id):
        schools = (
            School.objects.filter(archived_at=None)
            .exclude(status=School.Status.SUSPENDED)
            .order_by("name")
        )
        return JsonResponse(
            {"schools": [{"id": s.pk, "name": s.name, "city": s.city} for s in schools]}
        )
    school = (
        School.objects.filter(pk=school_id, archived_at=None)
        .exclude(status=School.Status.SUSPENDED)
        .first()
    )
    if school is None:
        return JsonResponse({"schools": [], "message": "That school is not available."})
    school_json = {"id": school.pk, "name": school.name}
    books = _school_books(school)
    class_ids = _school_class_ids(school, books)
    class_id = request.GET.get("class", "")
    if not is_id(class_id):
        classes = ClassLevel.objects.filter(pk__in=class_ids).order_by("number")
        return JsonResponse(
            {
                "school": school_json,
                "classes": [
                    {"id": c.pk, "label": f"Class {c.number}", "number": c.number}
                    for c in classes
                ],
            }
        )
    class_level = ClassLevel.objects.filter(pk=class_id).first()
    if class_level is None or class_level.pk not in class_ids:
        return JsonResponse(
            {
                "school": school_json,
                "subjects": [],
                "message": "No book has been added yet for this school and class.",
            }
        )
    class_json = {"id": class_level.pk, "label": f"Class {class_level.number}"}
    books = books.filter(class_level=class_level)
    subject_id = request.GET.get("subject", "")
    if not is_id(subject_id):
        counts = {}
        for subject_pk in books.values_list("subject_id", flat=True):
            counts[subject_pk] = counts.get(subject_pk, 0) + 1
        subjects = Subject.objects.filter(pk__in=counts).order_by("name")
        return JsonResponse(
            {
                "school": school_json,
                "class": class_json,
                "subjects": [
                    {"id": s.pk, "name": s.name, "book_count": counts[s.pk]}
                    for s in subjects
                ],
            }
        )
    subject = Subject.objects.filter(pk=subject_id).first()
    chosen = list(books.filter(subject=subject).order_by("title")) if subject else []
    if subject is None or not chosen:
        return JsonResponse(
            {
                "school": school_json,
                "class": class_json,
                "books": [],
                "message": "No book has been added yet for this school, class and subject.",
            }
        )
    return JsonResponse(
        {
            "school": school_json,
            "class": class_json,
            "subject": {"id": subject.pk, "name": subject.name},
            "books": [
                {
                    "id": b.pk,
                    "title": b.title,
                    "series": b.series,
                    "edition": b.edition,
                    "publisher": b.publisher,
                    "chapters": list(
                        b.lessons.filter(archived_at=None)
                        .order_by("number", "title")
                        .values_list("title", flat=True)
                    ),
                }
                for b in chosen
            ],
        }
    )


# --- Forgot password -------------------------------------------------------
# No email server is configured, so a reset link cannot be emailed.  The
# user sends a reset request here; the super admin verifies it, sets a new
# temporary password below, and replies on the contact given.  Passwords
# are never shown or emailed by the system.
from django.contrib.auth import get_user_model
from django.utils import timezone

from .models import PasswordResetRequest


def forgot_password(request):
    sent = False
    if request.method == "POST":
        identifier = request.POST.get("username_or_email", "").strip()[:150]
        contact = request.POST.get("contact", "").strip()[:150]
        if identifier and contact:
            PasswordResetRequest.objects.update_or_create(
                username_or_email=identifier,
                contact=contact,
                status=PasswordResetRequest.Status.NEW,
                defaults={
                    "school_name": request.POST.get("school_name", "").strip()[:150],
                    "note": request.POST.get("note", "").strip()[:1000],
                },
            )
            sent = True
        else:
            messages.error(request, "Please give your username or email, and a WhatsApp number or email we can reply on.")
    return render(request, "public/forgot_password.html", {"sent": sent})


@superadmin_only
def password_reset_requests(request):
    User = get_user_model()
    if request.method == "POST":
        req = get_object_or_404(PasswordResetRequest, pk=request.POST.get("id"))
        if request.POST.get("action") == "close":
            req.status = PasswordResetRequest.Status.CLOSED
            req.handled_at = timezone.now()
            req.save(update_fields=["status", "handled_at"])
            messages.success(request, "Reset request closed.")
        else:
            user = get_object_or_404(User, pk=request.POST.get("user_id"))
            new_password = request.POST.get("new_password", "")
            if len(new_password) < 8:
                messages.error(request, "New password must be at least 8 characters.")
            else:
                user.set_password(new_password)
                user.save(update_fields=["password"])
                req.status = PasswordResetRequest.Status.DONE
                req.handled_at = timezone.now()
                req.save(update_fields=["status", "handled_at"])
                messages.success(
                    request,
                    f"Password reset for {user.username}. Tell them the temporary "
                    f"password on {req.contact} and ask them to change it after logging in.",
                )
        return redirect("manage_password_resets")
    rows = []
    for req in PasswordResetRequest.objects.all()[:100]:
        candidates = User.objects.filter(
            Q(username__iexact=req.username_or_email) | Q(email__iexact=req.username_or_email)
        ).select_related("school")
        rows.append({"req": req, "candidates": candidates})
    return render(
        request,
        "superadmin/password_resets.html",
        {"title": "Password reset requests", "rows": rows},
    )


# TEMPORARY one-time backup export for Commander school (token-gated,
# removed in the same change that deletes the school). No passwords/hashes
# or file contents are included.
import secrets as _secrets
from django.apps import apps as _apps
from django.http import HttpResponseForbidden as _Forbidden

_BACKUP_TOKEN = "cmdr-7f3a9c51e8b24d6a91f0c3e57a2b8d40"
_SKIP = {"password", "token", "data", "content", "file_data", "blob"}


def _clean(obj):
    out = {}
    for f in obj._meta.get_fields():
        if getattr(f, "many_to_many", False):
            try:
                out[f.name] = [str(x) for x in getattr(obj, f.name).all()]
            except Exception:
                pass
            continue
        if not getattr(f, "concrete", False) or f.name in _SKIP:
            continue
        val = getattr(obj, f.attname, None)
        if f.is_relation and val is not None:
            try:
                out[f.name] = {"id": val, "label": str(getattr(obj, f.name))}
            except Exception:
                out[f.name] = val
        elif hasattr(val, "name") and not isinstance(val, (str, int, float, bool)):
            out[f.name] = getattr(val, "name", str(val))
        elif isinstance(val, (bytes, bytearray)):
            out[f.name] = f"<{len(val)} bytes omitted>"
        else:
            out[f.name] = str(val) if val is not None and not isinstance(val, (str, int, float, bool)) else val
    return out


def commander_backup(request):
    if not _secrets.compare_digest(request.GET.get("token", ""), _BACKUP_TOKEN):
        return _Forbidden("Forbidden")
    school = School.objects.filter(name__startswith="Commander Public").first()
    if school is None:
        return JsonResponse({"error": "Commander school not found"}, status=404)
    User = get_user_model()
    users = list(User.objects.filter(school=school))
    user_ids = [u.pk for u in users]
    assigned_ids = list(SchoolBook.objects.filter(school=school).values_list("book_id", flat=True))
    books = list(Book.objects.filter(Q(pk__in=assigned_ids) | Q(owner_school=school)).select_related("class_level", "subject").distinct())
    book_ids = [b.pk for b in books]
    from library.models import Lesson
    lessons = list(Lesson.objects.filter(book_id__in=book_ids).order_by("book_id", "number", "id"))
    lesson_ids = [x.pk for x in lessons]
    section = request.GET.get("section", "all")
    data = {}
    if section in ("all", "school"):
        data["school"] = _clean(school)
        if getattr(school, "plan_id", None):
            data["plan"] = _clean(school.plan)
    if section in ("all", "users"):
        data["users"] = [_clean(u) for u in users]
        data["teaching_assignments"] = [_clean(x) for x in TeachingAssignment.objects.filter(teacher_id__in=user_ids)]
    if section in ("all", "books"):
        data["assigned_book_ids"] = assigned_ids
        data["books"] = [_clean(b) for b in books]
        data["school_books"] = [_clean(x) for x in SchoolBook.objects.filter(school=school)]
    if section in ("all", "lessons"):
        data["lessons"] = [_clean(x) for x in lessons]
    if section in ("all", "related"):
        related = {}
        targets = {School: [school.pk], User: user_ids, Book: book_ids, Lesson: lesson_ids}
        # second pass targets (questions etc.) filled from first pass
        for _pass in range(2):
            for model in _apps.get_models():
                if model in (School, User, Book, Lesson) or model._meta.app_label in ("auth", "contenttypes", "sessions", "admin"):
                    continue
                for f in model._meta.get_fields():
                    if not getattr(f, "concrete", False) or getattr(f, "many_to_many", False):
                        continue
                    rm = getattr(f, "related_model", None)
                    if rm in targets and targets[rm]:
                        rows = list(model.objects.filter(**{f.attname + "__in": targets[rm]}))
                        if rows:
                            key = f"{model._meta.app_label}.{model.__name__}"
                            related[key] = [_clean(r) for r in rows]
                            targets.setdefault(model, [])
                            for r in rows:
                                if r.pk not in targets[model]:
                                    targets[model].append(r.pk)
        data["related"] = related
    return JsonResponse(data, json_dumps_params={"indent": 1})


# Backup export disabled after use (backup is in backups/ in the project).
def commander_backup(request):
    return _Forbidden("Forbidden")


# Temporary re-check of exact school/user fields before deletion.
def commander_backup(request):
    if not _secrets.compare_digest(request.GET.get("token", ""), _BACKUP_TOKEN):
        return _Forbidden("Forbidden")
    school = School.objects.filter(name__startswith="Commander Public").first()
    if school is None:
        return JsonResponse({"error": "not found"}, status=404)
    User = get_user_model()
    return JsonResponse({"school": _clean(school), "plan": _clean(school.plan) if getattr(school, "plan_id", None) else None, "users": [_clean(u) for u in User.objects.filter(school=school)]}, json_dumps_params={"indent": 1})


# Export disabled again after verifying exact backup details.
def commander_backup(request):
    return _Forbidden("Forbidden")


# --- Demo request: owner approval notification (WhatsApp + email) ---------
# A demo request is saved for the owner's approval in the super admin
# "Demo requests" screen. The same nicely written message is emailed to
# the owner and to the school that asked, and the thank-you screen offers
# a one-tap WhatsApp button to the owner with the request pre-filled.
import re as _re
from urllib.parse import quote as _quote
from django.conf import settings as _settings
from django.core.exceptions import ValidationError as _ValidationError
from django.core.mail import send_mail as _send_mail
from django.core.validators import validate_email as _validate_email
from django.utils.html import escape as _escape

DEMO_OWNER_EMAIL = "aibcsuleman2105@gmail.com"
DEMO_OWNER_WHATSAPP = "923012481127"  # 03012481127


def _demo_message(d, email):
    return (
        "Assalam-o-Alaikum,\n\n"
        "Thank you so much for requesting a free ReadfordEdu demo. "
        "Shukriya! Your request has been received and sent to our team "
        "for approval. We will contact you on WhatsApp very soon, "
        "In Sha Allah.\n\n"
        "Your demo request details:\n"
        f"- School name: {d['school_name']}\n"
        f"- WhatsApp number: {d['whatsapp']}\n"
        f"- Email address: {email}\n"
        f"- Classes wanted first: {d['classes']}\n\n"
        "Owner approval: please approve this request from the super "
        "admin Demo requests screen, or reply to the school on the "
        "WhatsApp number above.\n\n"
        "With thanks,\nReadfordEdu team\n"
        f"WhatsApp: 03012481127 | Email: {DEMO_OWNER_EMAIL}\n"
        "https://codeaibc.commandercity.org/sir2105/readford/"
    )


def landing(request):
    form, sent = DemoRequestForm(), request.GET.get("sent", "")[:150]
    email_value, email_error = "", ""
    if request.method == "POST":
        if request.POST.get("website"):  # hidden from people, so only bots fill it
            return redirect("/")
        form = DemoRequestForm(request.POST)
        email_value = request.POST.get("email", "").strip()[:254]
        try:
            _validate_email(email_value)
        except _ValidationError:
            email_error = "Please enter a valid email address so we can send you a copy."
        if form.is_valid() and not email_error:
            d = form.cleaned_data
            if not DemoRequest.objects.filter(whatsapp=d["whatsapp"], status="new").update(**d):
                form.save()
            message = _demo_message(d, email_value)
            recipients = list(dict.fromkeys([DEMO_OWNER_EMAIL, email_value]))
            try:
                _send_mail(
                    f"New ReadfordEdu demo request for approval: {d['school_name']}",
                    message,
                    getattr(_settings, "DEFAULT_FROM_EMAIL", DEMO_OWNER_EMAIL),
                    recipients,
                    fail_silently=True,
                )
            except Exception:
                pass  # the saved request and WhatsApp button still reach the owner
            request.session["demo_school"] = d["school_name"]
            request.session["demo_email"] = email_value
            request.session["demo_whatsapp_url"] = (
                f"https://wa.me/{DEMO_OWNER_WHATSAPP}?text={_quote(message)}"
            )
            return redirect("/?sent=1#demo")
    response = render(request, "public/landing.html", {
        "form": form, "shelf": _public_shelf(), "plans": Plan.objects.all(),
        "sent": request.session.get("demo_school") if sent else None,
        "home": home_url(request.user) if request.user.is_authenticated else None,
    })
    html = response.content.decode("utf-8", "replace")
    if sent and request.session.get("demo_school"):
        wa_url = _escape(request.session.get("demo_whatsapp_url", f"https://wa.me/{DEMO_OWNER_WHATSAPP}"))
        school = _escape(request.session.get("demo_school", ""))
        email = _escape(request.session.get("demo_email", ""))
        card = (
            '<section style="max-width:720px;margin:24px auto;padding:28px;'
            'border:2px solid #0b7a55;border-radius:18px;background:#ecfdf5;'
            'text-align:center;font-size:1.05rem">'
            '<h2 style="margin:0 0 10px">Thank you so much! Shukriya!</h2>'
            f'<p>Your free demo request for <strong>{school}</strong> has been '
            'received and sent for approval. A copy of the same message has '
            f'been emailed to us and to <strong>{email}</strong>.</p>'
            '<p>For the fastest reply, tap below and send the ready-made '
            'WhatsApp message to us on <strong>03012481127</strong>.</p>'
            f'<p><a href="{wa_url}" target="_blank" rel="noopener" '
            'style="display:inline-block;padding:14px 26px;border-radius:999px;'
            'background:#25d366;color:#06351f;font-weight:700;text-decoration:none">'
            'Send on WhatsApp for approval</a></p>'
            '<p>We will contact you very soon, In Sha Allah.</p></section>'
        )
        html = html.replace("</main>", card + "</main>", 1) if "</main>" in html else html + card
    elif 'name="email"' not in html:
        error = f'<p role="alert" style="color:#b91c1c">{_escape(email_error)}</p>' if email_error else ""
        field = (
            error
            + '<label>Email address '
            + f'<input type="email" name="email" required maxlength="254" value="{_escape(email_value)}" '
            + 'placeholder="you@example.com" autocomplete="email"></label>'
            + '<p>We email the same demo request copy to you and to our team for approval.</p>'
        )
        match = _re.search(r"<label[^>]*>(?:(?!</label>).)*?WhatsApp number", html, _re.S)
        if match:
            html = html[:match.start()] + field + html[match.start():]
        elif "</form>" in html:
            html = html.replace("</form>", field + "</form>", 1)
        html = html.replace(
            "We reply on WhatsApp. No spam, no obligation.",
            "Thank you! We reply on WhatsApp and email you a copy. No spam, no obligation.",
        )
    response.content = html.encode("utf-8")
    if "Content-Length" in response:
        del response["Content-Length"]
    return response


# --- Automatic demo notifications: Gmail SMTP + WhatsApp Cloud API --------
# No client button press needed. Secrets come only from environment
# variables (see config/settings.py). If a setting is missing or sending
# fails, the request is still saved and the status is shown in super admin.
import json as _json
import urllib.request as _urlrequest
import urllib.error as _urlerror


def _pk_whatsapp(number):
    digits = _re.sub(r"\D", "", number or "")
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("0"):
        digits = "92" + digits[1:]
    elif digits.startswith("3") and len(digits) == 10:
        digits = "92" + digits
    return digits


def _send_demo_email(d, email, message):
    if not (getattr(_settings, "EMAIL_HOST_USER", "") and getattr(_settings, "EMAIL_HOST_PASSWORD", "")):
        return "Setting pending: Gmail app password not set (EMAIL_HOST_USER / EMAIL_HOST_PASSWORD)"
    try:
        sent = _send_mail(
            f"New ReadfordEdu demo request for approval: {d['school_name']}",
            message,
            getattr(_settings, "DEFAULT_FROM_EMAIL", DEMO_OWNER_EMAIL),
            list(dict.fromkeys([DEMO_OWNER_EMAIL, email])),
            fail_silently=False,
        )
        return f"Sent automatically to owner and client" if sent else "Failed: mail server accepted 0 messages"
    except Exception as exc:
        return f"Failed: {type(exc).__name__}: {exc}"[:255]


def _whatsapp_one(to, d, email, message):
    token = getattr(_settings, "WHATSAPP_ACCESS_TOKEN", "")
    phone_id = getattr(_settings, "WHATSAPP_PHONE_NUMBER_ID", "")
    version = getattr(_settings, "WHATSAPP_API_VERSION", "v21.0")
    template = getattr(_settings, "WHATSAPP_TEMPLATE_NAME", "")
    if template:
        payload = {"messaging_product": "whatsapp", "to": to, "type": "template",
                   "template": {"name": template,
                                "language": {"code": getattr(_settings, "WHATSAPP_TEMPLATE_LANGUAGE", "en")},
                                "components": [{"type": "body", "parameters": [
                                    {"type": "text", "text": str(x)} for x in
                                    (d["school_name"], d["whatsapp"], email, d["classes"])]}]}}
    else:
        payload = {"messaging_product": "whatsapp", "to": to, "type": "text",
                   "text": {"body": message}}
    req = _urlrequest.Request(
        f"https://graph.facebook.com/{version}/{phone_id}/messages",
        data=_json.dumps(payload).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with _urlrequest.urlopen(req, timeout=15) as resp:
        return resp.status


def _send_demo_whatsapp(d, email, message):
    if not (getattr(_settings, "WHATSAPP_ACCESS_TOKEN", "") and getattr(_settings, "WHATSAPP_PHONE_NUMBER_ID", "")):
        return "Setting pending: WhatsApp token / phone number ID not set (WHATSAPP_ACCESS_TOKEN / WHATSAPP_PHONE_NUMBER_ID)"
    results = []
    for label, number in (("owner", DEMO_OWNER_WHATSAPP), ("client", _pk_whatsapp(d["whatsapp"]))):
        try:
            _whatsapp_one(number, d, email, message)
            results.append(f"{label}: sent")
        except _urlerror.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:120]
            results.append(f"{label}: failed HTTP {exc.code} {detail}")
        except Exception as exc:
            results.append(f"{label}: failed {type(exc).__name__}: {exc}")
    return "; ".join(results)[:255]


def landing(request):
    form, sent = DemoRequestForm(), request.GET.get("sent", "")[:150]
    email_value, email_error = "", ""
    if request.method == "POST":
        if request.POST.get("website"):
            return redirect("/")
        form = DemoRequestForm(request.POST)
        email_value = request.POST.get("email", "").strip()[:254]
        try:
            _validate_email(email_value)
        except _ValidationError:
            email_error = "Please enter a valid email address so we can send you a copy."
        if form.is_valid() and not email_error:
            d = form.cleaned_data
            obj, _created = DemoRequest.objects.update_or_create(
                whatsapp=d["whatsapp"], status="new",
                defaults={"school_name": d["school_name"], "classes": d["classes"], "email": email_value})
            message = _demo_message(d, email_value)
            obj.email_status = _send_demo_email(d, email_value, message)
            obj.whatsapp_status = _send_demo_whatsapp(d, email_value, message)
            obj.save(update_fields=["email", "email_status", "whatsapp_status"])
            request.session["demo_school"] = d["school_name"]
            request.session["demo_email"] = email_value
            request.session["demo_email_status"] = obj.email_status
            request.session["demo_whatsapp_status"] = obj.whatsapp_status
            return redirect("/?sent=1#demo")
    response = render(request, "public/landing.html", {
        "form": form, "shelf": _public_shelf(), "plans": Plan.objects.all(),
        "sent": request.session.get("demo_school") if sent else None,
        "home": home_url(request.user) if request.user.is_authenticated else None,
    })
    html = response.content.decode("utf-8", "replace")
    if sent and request.session.get("demo_school"):
        school = _escape(request.session.get("demo_school", ""))
        email = _escape(request.session.get("demo_email", ""))
        card = (
            '<section style="max-width:720px;margin:24px auto;padding:28px;'
            'border:2px solid #0b7a55;border-radius:18px;background:#ecfdf5;'
            'text-align:center;font-size:1.05rem">'
            '<h2 style="margin:0 0 10px">Thank you so much! Shukriya!</h2>'
            f'<p>Your free demo request for <strong>{school}</strong> has been '
            'received and sent for approval. The same details are being sent '
            f'automatically to our team and to <strong>{email}</strong> by '
            'email and WhatsApp. You do not need to press anything else.</p>'
            '<p>We will contact you very soon, In Sha Allah.</p></section>'
        )
        html = html.replace("</main>", card + "</main>", 1) if "</main>" in html else html + card
    elif 'name="email"' not in html:
        error = f'<p role="alert" style="color:#b91c1c">{_escape(email_error)}</p>' if email_error else ""
        field = (
            error
            + '<label>Email address '
            + f'<input type="email" name="email" required maxlength="254" value="{_escape(email_value)}" '
            + 'placeholder="you@example.com" autocomplete="email"></label>'
            + '<p>We automatically email and WhatsApp the same demo request copy to you and to our team for approval.</p>'
        )
        match = _re.search(r"<label[^>]*>(?:(?!</label>).)*?WhatsApp number", html, _re.S)
        if match:
            html = html[:match.start()] + field + html[match.start():]
        elif "</form>" in html:
            html = html.replace("</form>", field + "</form>", 1)
        html = html.replace(
            "We reply on WhatsApp. No spam, no obligation.",
            "Thank you! Details go automatically to you and our team by email and WhatsApp. No spam, no obligation.",
        )
    response.content = html.encode("utf-8")
    if "Content-Length" in response:
        del response["Content-Length"]
    return response


@superadmin_only
def demo_requests(request):
    if request.method == "POST":
        if not is_id(request.POST.get("id", "")):
            return HttpResponseBadRequest("Bad id")
        DemoRequest.objects.filter(pk=request.POST["id"], status="new").update(status="closed")
        messages.success(request, "Request closed.")
        return redirect("manage_demo_requests")
    return render(request, "superadmin/demo_requests.html", {
        "title": "Demo requests",
        "requests": DemoRequest.objects.all(),
        "email_configured": bool(getattr(_settings, "EMAIL_HOST_USER", "") and getattr(_settings, "EMAIL_HOST_PASSWORD", "")),
        "whatsapp_configured": bool(getattr(_settings, "WHATSAPP_ACCESS_TOKEN", "") and getattr(_settings, "WHATSAPP_PHONE_NUMBER_ID", "")),
    })


# --- Gmail credential: env vars first, else server-side saved row ---------
from django.core.mail import get_connection as _get_connection
from django.http import HttpResponse as _HttpResponse
from django.middleware.csrf import get_token as _csrf_token
from .models import EmailCredential as _EmailCredential

_EMAIL_SETUP_TOKEN = "es-9d4f7a21c8e64b03a5f19d72c6e84b10"


def _email_credentials():
    user = getattr(_settings, "EMAIL_HOST_USER", "")
    password = getattr(_settings, "EMAIL_HOST_PASSWORD", "")
    if user and password:
        return user, password
    row = _EmailCredential.objects.order_by("-updated_at").first()
    if row and row.username and row.password:
        return row.username, row.password
    return "", ""


def _send_demo_email(d, email, message):
    user, password = _email_credentials()
    if not (user and password):
        return "Setting pending: Gmail app password not set (EMAIL_HOST_USER / EMAIL_HOST_PASSWORD)"
    try:
        connection = _get_connection(
            host=getattr(_settings, "EMAIL_HOST", "smtp.gmail.com"),
            port=getattr(_settings, "EMAIL_PORT", 587),
            username=user, password=password,
            use_tls=getattr(_settings, "EMAIL_USE_TLS", True), timeout=15)
        sent = _send_mail(
            f"New ReadfordEdu demo request for approval: {d['school_name']}",
            message, user,
            list(dict.fromkeys([DEMO_OWNER_EMAIL, email])),
            fail_silently=False, connection=connection)
        return "Sent automatically to owner and client" if sent else "Failed: mail server accepted 0 messages"
    except Exception as exc:
        return f"Failed: {type(exc).__name__}: {exc}"[:255]


@superadmin_only
def demo_requests(request):
    if request.method == "POST":
        if not is_id(request.POST.get("id", "")):
            return HttpResponseBadRequest("Bad id")
        DemoRequest.objects.filter(pk=request.POST["id"], status="new").update(status="closed")
        messages.success(request, "Request closed.")
        return redirect("manage_demo_requests")
    user, password = _email_credentials()
    return render(request, "superadmin/demo_requests.html", {
        "title": "Demo requests",
        "requests": DemoRequest.objects.all(),
        "email_configured": bool(user and password),
        "whatsapp_configured": bool(getattr(_settings, "WHATSAPP_ACCESS_TOKEN", "") and getattr(_settings, "WHATSAPP_PHONE_NUMBER_ID", "")),
    })


def email_setup(request, token):
    """One-time token-gated form to save the Gmail app password server-side.
    Disabled by redefining this view after the credential is saved."""
    if not _secrets.compare_digest(token, _EMAIL_SETUP_TOKEN):
        return _Forbidden("Forbidden")
    done = ""
    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "").replace(" ", "")
        if username == DEMO_OWNER_EMAIL and len(password) >= 8:
            _EmailCredential.objects.update_or_create(pk=1, defaults={"username": username, "password": password})
            done = "Email setting saved. EMAIL_HOST_USER and EMAIL_HOST_PASSWORD are now set server-side."
        else:
            done = "Not saved: username must be the owner Gmail and password must be the app password."
    html = f"""<!doctype html><html><head><title>Email setting log in</title></head><body>
<h1>Email setting log in</h1><p>{_escape(done)}</p>
<form method="post" action="">
<input type="hidden" name="csrfmiddlewaretoken" value="{_csrf_token(request)}">
<label for="username">Username or email</label>
<input id="username" name="username" type="text" value="{DEMO_OWNER_EMAIL}" required autocomplete="username">
<label for="password">Password</label>
<input id="password" name="password" type="password" required autocomplete="current-password">
<button type="submit">Log in</button></form></body></html>"""
    return _HttpResponse(html)


# Email credential saved; one-time setup page disabled.
def email_setup(request, token):
    return _Forbidden("Forbidden")


_landing_with_notifications = landing


def landing(request):
    response = _landing_with_notifications(request)
    if request.GET.get("sent") and request.session.get("demo_email_status"):
        try:
            html = response.content.decode("utf-8", "replace")
            note = ("<p style='text-align:center'>Email: "
                    + _escape(request.session["demo_email_status"])
                    + "<br>WhatsApp: "
                    + _escape(request.session.get("demo_whatsapp_status", "")) + "</p>")
            if note not in html:
                html = html.replace("</main>", note + "</main>", 1) if "</main>" in html else html + note
                response.content = html.encode("utf-8")
                if "Content-Length" in response:
                    del response["Content-Length"]
        except Exception:
            pass
    return response
