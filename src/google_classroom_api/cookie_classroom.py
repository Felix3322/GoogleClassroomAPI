"""Google Classroom for a teacher, driven by the teacher's browser cookies.

This is the library's public Classroom API. It talks to the same private
endpoints as the Classroom web app (reverse-engineered, see
``docs/private-classroom-protocol.md``), so it needs no OAuth client and no
Google Cloud project — just the teacher's exported cookies. It runs headless:
no browser is involved at run time.

How far each method has been verified against the real servers is listed in
the README. One thing is still missing and raises instead of guessing:
assigning to *named* students — the web app expresses it only when a class has
at least two students, and the test class had one, so the request has not been
captured.

The object acts as one signed-in account. Opened as a teacher it creates,
publishes, grades and returns work; opened as a student (``account=<n>`` of a
student signed in in the same browser) it turns work in and answers questions.

Ids are returned as strings; every method accepts them as strings or ints.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional, Sequence, Union

from .web.classroom import (KIND_ANNOUNCEMENT, KIND_ASSIGNMENT, KIND_MATERIAL, KIND_QUESTION,
                            NEW_FILE_MIME, STATE_PUBLISHED, ClassroomWeb, course_id_from_url,
                            submission_file, submission_link)
from .web.session import WebSession

Id = Union[int, str]


class _Unchanged:
    """The default of the ``update_*`` arguments: leave that field as it is."""

    def __repr__(self) -> str:
        return "UNCHANGED"


#: Pass nothing (or this) to keep a field; pass ``None`` to clear a topic or a due date.
UNCHANGED: Any = _Unchanged()


class Classroom:
    def __init__(self, session: WebSession, *, language: str = "en", account: Optional[int] = None) -> None:
        self._c = ClassroomWeb(session, language=language, account=account)

    @classmethod
    def from_cookie_file(cls, path: str, *, keep_alive: bool = False, **kwargs) -> "Classroom":
        """Open with a Netscape ``cookies.txt`` (exported, or written by the sign-in helper).

        If that browser is signed in to several Google accounts, the file holds
        all of them. ``account=<n>`` picks one: it is the number in the web
        app's address bar, ``classroom.google.com/u/<n>/…``. Without it the
        default account (number 0) is used. :meth:`me` tells which one you got.

        ``keep_alive=True`` renews the session token every ten minutes of use
        and writes it back to the file (see ``WebSession.from_cookie_file``).
        It is meant for cookies from ``python -m google_classroom_api.login``;
        cookies exported from an everyday Chrome are never given a new token.
        """
        return cls(WebSession.from_cookie_file(path, keep_alive=keep_alive), **kwargs)

    def me(self) -> dict:
        """``{email, user_id}`` of the account this object acts as."""
        return {"email": self._c.signed_in_email(), "user_id": self._c.own_user_id()}

    # --- courses ------------------------------------------------------------------

    @staticmethod
    def course_id_from_url(url: str) -> int:
        """The course id inside any Classroom link of the course."""
        return course_id_from_url(url)

    def courses(self) -> list[dict]:
        """The signed-in teacher's courses: ``[{course_id, name, section}]``."""
        return self._c.list_courses()

    def course(self, course_id: Id) -> dict:
        """``{course_id, name, section}``."""
        return self._c.course_info(course_id)

    # --- people -------------------------------------------------------------------

    def students(self, course_id: Id) -> list[dict]:
        """``[{user_id, name, email, photo_url}]`` for every student of the class."""
        return self._c.list_students(course_id)

    # --- topics -------------------------------------------------------------------

    def topics(self, course_id: Id) -> list[dict]:
        """``[{topic_id, name, updated_ms}]``."""
        return self._c.list_topics(course_id)

    def ensure_topic(self, course_id: Id, name: str) -> dict:
        """The topic with this exact name, created if it does not exist yet."""
        return self._c.ensure_topic(course_id, name)

    def rename_topic(self, course_id: Id, topic_id: str, name: str) -> None:
        self._c.rename_topic(course_id, topic_id, name)

    def delete_topic(self, course_id: Id, topic_id: str) -> None:
        """Delete a topic. The posts filed under it are kept; they lose the topic."""
        self._c.delete_topic(course_id, topic_id)

    # --- classwork ----------------------------------------------------------------

    def classwork(self, course_id: Id) -> list[dict]:
        """Everything on the Classwork page, drafts included.

        ``[{item_id, kind, title, text, state, topic_id, points, due,
        due_has_time, attachment_ids}]``. ``kind`` is ``"assignment"``,
        ``"material"`` or ``"question"``; ``state`` is 2 for published, 3 for
        draft; ``due`` is an aware UTC datetime or ``None``. A question also has
        ``choices``: the answers of a multiple-choice question, ``None`` for a
        short-answer one.
        """
        return self._c.list_classwork(course_id)

    def assignments(self, course_id: Id) -> list[dict]:
        """Assignments and assignment drafts (see :meth:`classwork` for the fields)."""
        return [row for row in self.classwork(course_id) if row["kind"] == KIND_ASSIGNMENT]

    def materials(self, course_id: Id) -> list[dict]:
        """Materials and material drafts (see :meth:`classwork` for the fields)."""
        return [row for row in self.classwork(course_id) if row["kind"] == KIND_MATERIAL]

    def questions(self, course_id: Id) -> list[dict]:
        """Questions and question drafts (see :meth:`classwork` for the fields)."""
        return [row for row in self.classwork(course_id) if row["kind"] == KIND_QUESTION]

    def item(self, course_id: Id, item_id: Id) -> dict:
        """One assignment, question, material or announcement, as :meth:`classwork` lists it.

        Raises ``LookupError`` when the class has no such item (or it was deleted).
        """
        row = self._c.get_item(course_id, item_id)
        if row is None:
            raise LookupError(f"course {course_id} has no item {item_id}")
        return row

    @staticmethod
    def is_published(item: dict) -> bool:
        return item.get("state") == STATE_PUBLISHED

    # --- changing an item: only what you pass ---------------------------------------

    def _rewrite(self, course_id: Id, item_id: Id, kind: Optional[str], *, title: Any = UNCHANGED,
                 text: Any = UNCHANGED, points: Any = UNCHANGED, topic: Any = UNCHANGED,
                 due: Any = UNCHANGED, due_has_time: bool = True, choices: Any = UNCHANGED,
                 show_classmates: Any = UNCHANGED, allow_edit: Any = UNCHANGED,
                 publish: bool = False) -> dict:
        """Classroom's update call replaces the whole item, so read it first and
        send back everything that was not asked to change — attachments included."""
        now = self.item(course_id, item_id)
        if kind is not None and now["kind"] != kind:
            raise ValueError(f"item {item_id} is a {now['kind']}, not a {kind}")
        kind = now["kind"]
        title = now["title"] if title is UNCHANGED else title
        text = now["text"] if text is UNCHANGED else text
        if topic is UNCHANGED:
            topic_id = now["topic_id"]
        else:
            topic_id = self.ensure_topic(course_id, topic)["topic_id"] if topic else None
        published = publish or now["state"] == STATE_PUBLISHED
        attachments = [int(a) for a in now["attachment_ids"]]
        if kind in (KIND_MATERIAL, KIND_ANNOUNCEMENT):
            return self._c.update_item(kind, course_id, item_id, title, text=text,
                                       attachment_ids=attachments, topic_id=topic_id, publish=published)
        if due is UNCHANGED:
            due, due_has_time = now["due"], now["due_has_time"]
        common = dict(instructions=text, points=now["points"] if points is UNCHANGED else points,
                      attachment_ids=attachments, topic_id=topic_id, due=due, due_has_time=due_has_time,
                      publish=published)
        if kind == KIND_QUESTION:
            choices = (now.get("choices") or ()) if choices is UNCHANGED else (choices or ())
            switches = {
                "show_classmates": now.get("show_classmates", True) if show_classmates is UNCHANGED else show_classmates,
                "allow_edit": now.get("allow_edit", False) if allow_edit is UNCHANGED else allow_edit,
            }
            return self._c.update_question(course_id, item_id, title, choices=choices, **switches, **common)
        return self._c.update_assignment(course_id, item_id, title, **common)

    def publish(self, course_id: Id, item_id: Id) -> dict:
        """Publish a draft of any kind exactly as it is. Returns ``{item_id, title, state}``."""
        return self._rewrite(course_id, item_id, None, publish=True)

    # --- assignments ----------------------------------------------------------------

    def _attachments(self, course_id: Id, item_id: int, kind: str, form_url: Optional[str],
                     link_urls: Sequence[str], drive_files: Sequence[Any] = ()) -> list[int]:
        """Attach to a draft that was just created; if that fails the draft is removed
        again, so a failed call leaves nothing behind."""
        try:
            ids = [int(self._c.attach_form(course_id, item_id, form_url))] if form_url else []
            for entry in drive_files:
                file, share = (entry, "view") if isinstance(entry, str) else entry
                ids.append(int(self._c.attach_drive_file(course_id, item_id, file, share)))
            return ids + [int(self._c.attach_link(course_id, item_id, url)) for url in link_urls]
        except Exception:
            self._c.delete_item(course_id, item_id, kind)
            raise

    def create_assignment(
        self,
        course_id: Id,
        title: str,
        *,
        instructions: str = "",
        points: int = 100,
        topic: Optional[str] = None,
        due: Optional[datetime] = None,
        due_has_time: bool = True,
        form_url: Optional[str] = None,
        link_urls: Sequence[str] = (),
        drive_files: Sequence[Any] = (),
        publish: bool = True,
        student_ids: Optional[Sequence[str]] = None,
    ) -> dict:
        """Create an assignment for the whole class, optionally with a Google Form
        and plain links attached.

        ``publish=False`` leaves it as a draft students cannot see. Returns
        ``{item_id, title, state}``.

        ``drive_files`` attaches files from your Drive (Docs, Slides, Sheets,
        PDFs, …): each entry is the file's link, or ``(link, share)`` with
        ``share`` one of ``"view"`` (the default), ``"edit"`` or ``"copy"`` — a
        copy for each student.

        ``form_url`` must be the form's own link, ``…/forms/d/<fileId>/edit``:
        Classroom does not recognise the public responder link
        (``…/forms/d/e/…/viewform``) as a form. If attaching fails, the
        half-made draft is deleted and the error is raised.
        """
        if student_ids:
            raise NotImplementedError(
                "assigning to named students is not reverse-engineered yet: the Classroom web app "
                "only expresses it in a class with at least two students, and it has not been "
                "captured. Nothing was created.")
        topic_id = self.ensure_topic(course_id, topic)["topic_id"] if topic else None
        draft = self._c.create_assignment(course_id, title, instructions=instructions, points=points,
                                          topic_id=topic_id, due=due, due_has_time=due_has_time)
        item_id = int(draft["item_id"])
        attachments = self._attachments(course_id, item_id, KIND_ASSIGNMENT, form_url, link_urls, drive_files)
        if not (publish or attachments):
            return draft
        return self._c.update_assignment(course_id, item_id, title, instructions=instructions,
                                         points=points, attachment_ids=attachments, topic_id=topic_id,
                                         due=due, due_has_time=due_has_time, publish=publish)

    def update_assignment(
        self,
        course_id: Id,
        item_id: Id,
        title: Any = UNCHANGED,
        *,
        instructions: Any = UNCHANGED,
        points: Any = UNCHANGED,
        topic: Any = UNCHANGED,
        due: Any = UNCHANGED,
        due_has_time: bool = True,
        publish: bool = False,
    ) -> dict:
        """Change an assignment. Only what you pass changes; attachments are kept.

        ``topic=None`` takes it out of its topic and ``due=None`` removes the due
        date. ``publish=True`` also publishes a draft; a published assignment
        stays published either way.
        """
        return self._rewrite(course_id, item_id, KIND_ASSIGNMENT, title=title, text=instructions,
                             points=points, topic=topic, due=due, due_has_time=due_has_time,
                             publish=publish)

    def delete_assignment(self, course_id: Id, item_id: Id) -> None:
        """Delete an assignment or assignment draft."""
        self._c.delete_item(course_id, item_id, KIND_ASSIGNMENT)

    # --- questions ----------------------------------------------------------------

    def create_question(
        self,
        course_id: Id,
        question: str,
        *,
        choices: Sequence[str] = (),
        instructions: str = "",
        points: int = 100,
        topic: Optional[str] = None,
        due: Optional[datetime] = None,
        due_has_time: bool = True,
        show_classmates: bool = True,
        allow_edit: bool = False,
        publish: bool = True,
    ) -> dict:
        """Ask the class a question: short answer, or multiple choice when ``choices`` is given.

        ``publish=False`` leaves it as a draft students cannot see. Returns
        ``{item_id, title, state}``.

        ``show_classmates`` is the composer's first checkbox: students see and
        reply to each other's answers (short answer) or see the class summary
        (multiple choice). ``allow_edit`` lets students change a short answer
        after turning it in. The defaults are the composer's.
        """
        topic_id = self.ensure_topic(course_id, topic)["topic_id"] if topic else None
        draft = self._c.create_question(course_id, question, choices=choices, instructions=instructions,
                                        points=points, topic_id=topic_id, due=due,
                                        due_has_time=due_has_time, show_classmates=show_classmates,
                                        allow_edit=allow_edit)
        if not publish:
            return draft
        return self._c.update_question(course_id, int(draft["item_id"]), question, choices=choices,
                                       instructions=instructions, points=points, topic_id=topic_id,
                                       due=due, due_has_time=due_has_time, publish=True,
                                       show_classmates=show_classmates, allow_edit=allow_edit)

    def update_question(
        self,
        course_id: Id,
        item_id: Id,
        question: Any = UNCHANGED,
        *,
        choices: Any = UNCHANGED,
        instructions: Any = UNCHANGED,
        points: Any = UNCHANGED,
        topic: Any = UNCHANGED,
        due: Any = UNCHANGED,
        due_has_time: bool = True,
        show_classmates: Any = UNCHANGED,
        allow_edit: Any = UNCHANGED,
        publish: bool = False,
    ) -> dict:
        """Change a question. Only what you pass changes.

        ``choices=[...]`` makes it multiple choice with those answers.
        """
        return self._rewrite(course_id, item_id, KIND_QUESTION, title=question, text=instructions,
                             points=points, topic=topic, due=due, due_has_time=due_has_time,
                             choices=choices, show_classmates=show_classmates, allow_edit=allow_edit,
                             publish=publish)

    def delete_question(self, course_id: Id, item_id: Id) -> None:
        """Delete a question or question draft of either type."""
        self._c.delete_question(course_id, item_id)

    # --- materials ------------------------------------------------------------------

    def create_material(self, course_id: Id, title: str, *, description: str = "",
                        topic: Optional[str] = None, link_urls: Sequence[str] = (),
                        drive_files: Sequence[Any] = (), publish: bool = True) -> dict:
        """Create a material (reading, links) on the Classwork page.

        ``publish=False`` keeps it a draft. Returns ``{item_id, title, state}``.
        """
        topic_id = self.ensure_topic(course_id, topic)["topic_id"] if topic else None
        draft = self._c.create_item(KIND_MATERIAL, course_id, title, text=description, topic_id=topic_id)
        item_id = int(draft["item_id"])
        attachments = self._attachments(course_id, item_id, KIND_MATERIAL, None, link_urls, drive_files)
        if not (publish or attachments):
            return draft
        return self._c.update_item(KIND_MATERIAL, course_id, item_id, title, text=description,
                                   attachment_ids=attachments, topic_id=topic_id, publish=publish)

    def update_material(self, course_id: Id, item_id: Id, title: Any = UNCHANGED, *,
                        description: Any = UNCHANGED, topic: Any = UNCHANGED,
                        publish: bool = False) -> dict:
        """Change a material. Only what you pass changes; attachments are kept."""
        return self._rewrite(course_id, item_id, KIND_MATERIAL, title=title, text=description,
                             topic=topic, publish=publish)

    def delete_material(self, course_id: Id, item_id: Id) -> None:
        self._c.delete_item(course_id, item_id, KIND_MATERIAL)

    # --- announcements ------------------------------------------------------------

    def announcements(self, course_id: Id, *, drafts: bool = False) -> list[dict]:
        """Announcements on the Stream page (``text`` holds the words), or the saved drafts."""
        return self._c.list_announcements(course_id, drafts=drafts)

    def create_announcement(self, course_id: Id, text: str, *, publish: bool = True) -> dict:
        """Post an announcement to the class stream; ``publish=False`` saves a draft."""
        draft = self._c.create_item(KIND_ANNOUNCEMENT, course_id, "", text=text)
        if not publish:
            return draft
        return self._c.update_item(KIND_ANNOUNCEMENT, course_id, int(draft["item_id"]), "", text=text,
                                   publish=True)

    def update_announcement(self, course_id: Id, item_id: Id, text: Any = UNCHANGED, *,
                            publish: bool = False) -> dict:
        """Change the words of an announcement, and/or post a draft."""
        return self._rewrite(course_id, item_id, KIND_ANNOUNCEMENT, text=text, publish=publish)

    def delete_announcement(self, course_id: Id, item_id: Id) -> None:
        self._c.delete_item(course_id, item_id, KIND_ANNOUNCEMENT)

    # --- grading ------------------------------------------------------------------

    def return_work_many(self, course_id: Id, item_id: Id, grades: dict) -> list[dict]:
        """Return the work of several students on one item: ``{student_id: grade}``,
        ``None`` for no grade. Returns the submissions.

        This sends one request per student. The web app's single request for
        several students could not be captured (the test class has one student),
        and a request with two entries for two different items was refused by
        the server, so nothing of that kind is sent.
        """
        return [self._c.return_work(course_id, item_id, int(student), grade)
                for student, grade in grades.items()]

    # --- comments -----------------------------------------------------------------

    def class_comments(self, course_id: Id, item_id: Id, *, include_deleted: bool = False) -> list[dict]:
        """Comments under a post that the whole class sees, newest first:
        ``[{comment_id, kind, author_id, text, created_ms, updated_ms, deleted, …}]``."""
        return self._c.list_comments(course_id, item_id, include_deleted=include_deleted)

    def add_class_comment(self, course_id: Id, item_id: Id, text: str) -> dict:
        """Post a comment under an assignment, question or material, as yourself."""
        return self._c.add_comment(course_id, item_id, text)

    def private_comments(self, course_id: Id, item_id: Id, student_id: Optional[Id] = None, *,
                         include_deleted: bool = False) -> list[dict]:
        """The private comments between one student and the teachers on one piece of work,
        newest first.

        A teacher passes the student's id; a student leaves it out (it is their own work).
        """
        student = int(student_id) if student_id is not None else int(self._c.own_user_id())
        return self._c.list_comments(course_id, item_id, student, include_deleted=include_deleted)

    def add_private_comment(self, course_id: Id, item_id: Id, text: str,
                            student_id: Optional[Id] = None) -> dict:
        """Write a private comment on one student's work: as the teacher to that student
        (``student_id``), or as the student to the teacher (leave ``student_id`` out)."""
        student = int(student_id) if student_id is not None else int(self._c.own_user_id())
        return self._c.add_comment(course_id, item_id, text, student)

    def delete_class_comment(self, course_id: Id, item_id: Id, comment_id: Id) -> dict:
        """Delete a class comment (your own; a teacher can delete anybody's)."""
        return self._c.delete_comment(course_id, item_id, str(comment_id))

    def delete_private_comment(self, course_id: Id, item_id: Id, comment_id: Id,
                               student_id: Optional[Id] = None) -> dict:
        """Delete a private comment. A teacher passes the id of the student whose work it is on."""
        student = int(student_id) if student_id is not None else int(self._c.own_user_id())
        return self._c.delete_comment(course_id, item_id, str(comment_id), student)

    def missing_work_grade(self, course_id: Id) -> dict:
        """``{enabled, percent}``: whether missing work gets a grade automatically."""
        return self._c.get_missing_work_grade(course_id)

    def set_missing_work_grade(self, course_id: Id, *, enabled: bool,
                               percent: Optional[float] = None) -> dict:
        """Turn the default grade for missing work on or off, and set its percentage."""
        return self._c.set_missing_work_grade(course_id, enabled=enabled, percent=percent)

    def submissions(self, course_id: Id, item_id: Id) -> list[dict]:
        """Submission records of one assignment.

        ``[{student_id, item_id, state, state_code, updated_ms, turned_in_ms,
        answer, answer_type, attachments, grade, draft_grade, grade_history,
        raw}]``. ``attachments`` is what the student attached:
        ``[{attachment_id, kind, title, url, drive_id, mime_type}]`` with
        ``kind`` ``"link"`` or ``"drive_file"``.
        ``state`` is ``"assigned"``, ``"turned_in"``, ``"returned"`` or
        ``"unsubmitted"``; ``answer`` is a student's answer to a question;
        ``grade`` is what the student sees (set by :meth:`return_work`),
        ``draft_grade`` what only teachers see. Students who were in the class
        when the work was published have a record; one who joined later has
        none until something happens to their work.
        """
        return self._c.list_submissions(course_id, item_id)

    def submissions_raw(self, course_id: Id, item_id: Id) -> list:
        """The same records exactly as the server sent them."""
        return self._c.list_submissions_raw(course_id, item_id)

    def set_draft_grade(self, course_id: Id, item_id: Id, student_id: Id, grade: float) -> dict:
        """Give one student a draft grade (teachers only see it until work is returned)."""
        return self._c.set_draft_grade(course_id, item_id, int(student_id), grade)

    def clear_draft_grade(self, course_id: Id, item_id: Id, student_id: Id) -> dict:
        """Remove one student's draft grade."""
        return self._c.set_draft_grade(course_id, item_id, int(student_id), None)

    def return_work(self, course_id: Id, item_id: Id, student_id: Id, grade: Any = UNCHANGED) -> dict:
        """Return one student's work. This is what shows the grade to the student.

        Without ``grade`` the student's current draft grade is returned (or no
        grade, if there is none); ``grade=<number>`` sets and returns that
        grade; ``grade=None`` returns the work ungraded. Returns the
        submission, now ``state == "returned"``.
        """
        if grade is UNCHANGED:
            current = [s for s in self._c.list_submissions(course_id, item_id)
                       if s["student_id"] == str(student_id)]
            if not current:
                raise LookupError(f"student {student_id} has no submission of item {item_id}")
            grade = current[0]["draft_grade"]
        return self._c.return_work(course_id, item_id, int(student_id), grade)

    # --- as a student ---------------------------------------------------------------
    #
    # These act on the signed-in account's own work, so open the object with a
    # student's cookies (or with ``account=<n>`` of a student).

    def my_submission(self, course_id: Id, item_id: Id) -> dict:
        """Your own submission of one assignment or question (fields as in :meth:`submissions`)."""
        return self._c.own_submission(course_id, item_id)

    def turn_in(self, course_id: Id, item_id: Id) -> dict:
        """Mark an assignment as done. Returns your submission, now ``state == "turned_in"``."""
        return self._c.turn_in(course_id, item_id)

    def unsubmit(self, course_id: Id, item_id: Id) -> dict:
        """Take turned-in work back. Returns your submission, now ``state == "unsubmitted"``."""
        return self._c.unsubmit(course_id, item_id)

    def add_link(self, course_id: Id, item_id: Id, url: str) -> dict:
        """Attach a link to your work (before turning it in). Returns your submission;
        what is attached is under ``attachments``."""
        return self._c.add_own_attachment(course_id, item_id, submission_link(url))

    def add_new_file(self, course_id: Id, item_id: Id, kind: str = "doc") -> dict:
        """Have Classroom create an empty Google file in your Drive and attach it to your work.

        ``kind`` is ``"doc"``, ``"slides"``, ``"sheet"`` or ``"drawing"``.
        """
        if kind not in NEW_FILE_MIME:
            raise ValueError(f"kind must be one of {sorted(NEW_FILE_MIME)}")
        return self._c.add_own_attachment(course_id, item_id, submission_file(None, NEW_FILE_MIME[kind]))

    def add_new_doc(self, course_id: Id, item_id: Id) -> dict:
        """Have Classroom create an empty Google Doc in your Drive and attach it to your work."""
        return self.add_new_file(course_id, item_id, "doc")

    def add_drive_file(self, course_id: Id, item_id: Id, drive_id: str,
                       mime_type: Optional[str] = None) -> dict:
        """Attach a file that is already in your Drive, by its file id.

        The type may be left out; Classroom fills in title and type. It has to
        be a file you can still edit: one that was already turned in with other
        work is refused.
        """
        return self._c.add_own_attachment(course_id, item_id, submission_file(drive_id, mime_type))

    def remove_attachment(self, course_id: Id, item_id: Id, attachment_id: Id) -> dict:
        """Detach one attachment from your work (``attachment_id`` from ``attachments``)."""
        return self._c.remove_own_attachment(course_id, item_id, str(attachment_id))

    def answer_question(self, course_id: Id, item_id: Id, answer: str) -> dict:
        """Answer a question and turn the answer in.

        ``answer`` is the text for a short-answer question, or one of the
        choices for a multiple-choice one; which of the two the question is, is
        read from your submission record first.
        """
        mine = self._c.own_submission(course_id, item_id)
        if mine["answer_type"] == 2:
            # Replayed: the server stores any text as the picked choice, so check it here.
            choices = self.item(course_id, item_id).get("choices") or []
            if answer not in choices:
                raise ValueError(f"{answer!r} is not one of the choices {choices}")
            return self._c.answer_question(course_id, item_id, choice=answer)
        if mine["answer_type"] == 1:
            return self._c.answer_question(course_id, item_id, text=answer)
        raise ValueError(f"item {item_id} is not a question")

    def question_summary(self, course_id: Id, item_id: Id) -> dict:
        """``{choice: number of students who picked it}`` for a multiple-choice question."""
        return self._c.question_summary(course_id, item_id)


__all__ = ["Classroom", "UNCHANGED", "course_id_from_url"]
