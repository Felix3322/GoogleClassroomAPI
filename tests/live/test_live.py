"""Live tests against the real Google servers. These are the ones that count.

They are skipped unless you point them at a signed-in session and at
throwaway objects you own:

    GCA_COOKIE_FILE     Netscape cookies.txt exported from a browser where the
                        test account is signed in
    GCA_LIVE_FORM_ID    file id of a scratch Google Form owned by that account
                        (the part after /forms/d/ in its edit link); optional,
                        needed by the form-attachment test and by the opt-in
                        web Forms tests (GCA_WEB_FORMS=1: they pass with cookies
                        from `python -m google_classroom_api.login` and fail with
                        cookies exported from an everyday Chrome)
    GCA_LIVE_COURSE_ID  numeric id of a scratch Classroom class it teaches

    pytest tests/live -k TestClassroom -v

Every check reads the result back from Google, so a pass means the server
really stored the change. The Classroom tests only ever create drafts, which
students cannot see, and delete what they create; they leave one topic
("cfb live topic") in the class and put the missing-work setting back.
"""

from __future__ import annotations

import os
import shutil
import time

import pytest

from google_classroom_api.web import ClassroomWeb, FormsWeb, WebProtocolError, WebSession
from google_classroom_api.web import classroom as cw

COOKIES = os.environ.get("GCA_COOKIE_FILE")
FORM_ID = os.environ.get("GCA_LIVE_FORM_ID")
COURSE_ID = os.environ.get("GCA_LIVE_COURSE_ID")

# The Forms editor was refused with cookies exported from an everyday Chrome
# (redirected to the read-only page or to sign-in) and works with the cookies
# written by `python -m google_classroom_api.login`; both measured. The TestForm
# checks are therefore opt-in via GCA_WEB_FORMS=1. They change the settings of
# the form and put them back, and add and delete one question.
WEB_FORMS = os.environ.get("GCA_WEB_FORMS") == "1"
# Publishing notifies the students of the class, so those tests are opt-in.
PUBLISH = os.environ.get("GCA_LIVE_PUBLISH") == "1"
# The teacher-and-student loop needs a test student signed in in the same browser: the number
# of that account in the web app's address bar (classroom.google.com/u/<n>/).
STUDENT_ACCOUNT = os.environ.get("GCA_LIVE_STUDENT_ACCOUNT")
# Link of any file in the teacher's own Drive, for the Drive-attachment test.
DRIVE_FILE = os.environ.get("GCA_LIVE_DRIVE_FILE")
# Renewing really changes the session token, and the newest cookies are written back to
# GCA_COOKIE_FILE, so those tests are opt-in too.
RENEW = os.environ.get("GCA_LIVE_RENEW") == "1"

pytestmark = pytest.mark.skipif(not COOKIES, reason="set GCA_COOKIE_FILE to run against real Google")


@pytest.fixture(scope="module")
def session() -> WebSession:
    return WebSession.from_cookie_file(COOKIES)


def fresh(session: WebSession):
    return FormsWeb(session).open(FORM_ID)


@pytest.mark.skipif(not (FORM_ID and WEB_FORMS),
                    reason="web Forms editing needs cookies from the sign-in helper; set GCA_LIVE_FORM_ID "
                           "and GCA_WEB_FORMS=1 to run it (cookies exported from Chrome are refused)")
class TestForm:
    def test_settings_are_stored_by_google(self, session):
        before = fresh(session).settings()
        try:
            editor = fresh(session)
            editor.set_quiz(is_quiz=True, release_grades_immediately=not before["release_grades_immediately"],
                            show_correct_answers=not before["show_correct_answers"])
            editor.set_after_submit(allow_response_edits=not before["allow_response_edits"])
            editor.set_responder(shuffle_questions=not before["shuffle_questions"],
                                 progress_bar=not before["progress_bar"])
            after = fresh(session).settings()
            assert after["is_quiz"] is True
            for key in ("release_grades_immediately", "show_correct_answers", "allow_response_edits",
                        "shuffle_questions", "progress_bar"):
                assert after[key] == (not before[key]), key
        finally:
            editor = fresh(session)
            editor.set_quiz(is_quiz=before["is_quiz"],
                            release_grades_immediately=before["release_grades_immediately"],
                            show_correct_answers=before["show_correct_answers"])
            editor.set_after_submit(allow_response_edits=before["allow_response_edits"])
            editor.set_responder(shuffle_questions=before["shuffle_questions"],
                                 progress_bar=before["progress_bar"])
        assert fresh(session).settings() == before

    def test_question_keeps_its_ids_through_move_and_rewrite(self, session):
        editor = fresh(session)
        count = len(editor.items)
        item_id, question_id = editor.add_question(
            "single", "live test question", options=["a", "b"], correct=["a"], points=1)
        try:
            items = fresh(session).items
            assert len(items) == count + 1
            assert items[-1][0] == item_id and items[-1][4][0][0] == question_id

            if count:
                editor.move_item(count, 0)
                items = fresh(session).items
                assert items[0][0] == item_id and items[0][4][0][0] == question_id
                editor.move_item(0, count)

            editor.replace_question(count, item_id, question_id, "single", "live test question (edited)",
                                    options=["a", "b", "c"], correct=["a"], points=1)
            last = fresh(session).items[-1]
            assert (last[0], last[1], last[4][0][0]) == (item_id, "live test question (edited)", question_id)
            assert [option[0] for option in last[4][0][1]] == ["a", "b", "c"]
        finally:
            current = fresh(session)
            index = [item[0] for item in current.items].index(item_id)
            current.delete_item(index)
        assert len(fresh(session).items) == count

    def test_responses_can_be_listed_and_read(self, session):
        editor = fresh(session)
        for entry in editor.list_responses()[:3]:
            response = editor.get_response(entry["response_id"])
            assert response["email"] == entry["email"]
            assert isinstance(response["answers"], dict)


@pytest.mark.skipif(not COURSE_ID, reason="set GCA_LIVE_COURSE_ID")
class TestClassroom:
    def test_topic_is_created_once_and_listed(self, session):
        web = ClassroomWeb(session)
        name = "cfb live topic"
        first = web.ensure_topic(int(COURSE_ID), name)
        second = web.ensure_topic(int(COURSE_ID), name)
        assert first["topic_id"] == second["topic_id"]
        assert name in [topic["name"] for topic in web.list_topics(int(COURSE_ID))]

    def test_missing_work_grade_round_trip(self, session):
        web = ClassroomWeb(session)
        course = int(COURSE_ID)
        before = web.get_missing_work_grade(course)
        target = 35.0 if before["percent"] != 35.0 else 40.0
        try:
            assert web.set_missing_work_grade(course, enabled=True, percent=target) == {
                "enabled": True, "percent": target}
            assert web.set_missing_work_grade(course, enabled=False) == {"enabled": False, "percent": target}
        finally:
            web.set_missing_work_grade(course, enabled=before["enabled"], percent=before["percent"])
        assert web.get_missing_work_grade(course) == before

    def test_roster_lists_the_students_with_ids_and_emails(self, session):
        students = ClassroomWeb(session).list_students(int(COURSE_ID))
        assert students, "the live test class should have at least one student"
        assert all(s["user_id"].isdigit() and "@" in (s["email"] or "") for s in students)

    def test_assignment_is_listed_under_its_topic_and_deleted(self, session):
        from google_classroom_api import Classroom
        cls = Classroom(session)
        course = int(COURSE_ID)
        topic = cls.ensure_topic(course, "cfb live topic")
        draft = cls.create_assignment(course, f"cfb live delete {int(time.time())}", topic="cfb live topic",
                                      publish=False)
        listed = [a for a in cls.assignments(course) if a["item_id"] == str(draft["item_id"])]
        assert listed and listed[0]["topic_id"] == topic["topic_id"] and listed[0]["state"] == cw.STATE_DRAFT
        cls.delete_assignment(course, int(draft["item_id"]))
        assert all(a["item_id"] != str(draft["item_id"]) for a in cls.assignments(course))

    def test_named_students_are_refused_rather_than_sent_to_everyone(self, session):
        from google_classroom_api import Classroom
        before = {a["item_id"] for a in Classroom(session).assignments(int(COURSE_ID))}
        with pytest.raises(NotImplementedError):
            Classroom(session).create_assignment(int(COURSE_ID), "must not exist", student_ids=["1"])
        assert {a["item_id"] for a in Classroom(session).assignments(int(COURSE_ID))} == before

    def test_draft_assignment_can_be_created_and_rewritten(self, session):
        web = ClassroomWeb(session)
        title = f"cfb live draft {int(time.time())}"
        draft = web.create_assignment(int(COURSE_ID), title, instructions="Created by a live test.")
        try:
            assert draft["state"] == cw.STATE_DRAFT and draft["title"] == title
            renamed = web.update_assignment(int(COURSE_ID), int(draft["item_id"]), title + " (edited)",
                                            instructions="Edited by a live test.")
            assert renamed["state"] == cw.STATE_DRAFT and renamed["title"] == title + " (edited)"
        finally:
            web.delete_assignment(int(COURSE_ID), int(draft["item_id"]))

    def test_all_courses_are_listed_and_include_the_test_class(self, session):
        from google_classroom_api import Classroom
        courses = Classroom(session).courses()
        assert COURSE_ID in [c["course_id"] for c in courses]
        assert all(c["name"] for c in courses)

    def test_material_draft_with_a_link_is_created_listed_and_deleted(self, session):
        from google_classroom_api import Classroom
        cls, course = Classroom(session), int(COURSE_ID)
        made = cls.create_material(course, f"gca live material {int(time.time())}", description="Live test.",
                                   link_urls=["https://example.com/"], publish=False)
        item_id = str(made["item_id"])
        try:
            listed = [m for m in cls.materials(course) if m["item_id"] == item_id]
            assert listed and listed[0]["state"] == cw.STATE_DRAFT and listed[0]["text"] == "Live test."
            assert all(a["item_id"] != item_id for a in cls.assignments(course)), "a material is not an assignment"
        finally:
            cls.delete_material(course, int(item_id))
        assert all(m["item_id"] != item_id for m in cls.materials(course))

    def test_announcement_draft_is_created_listed_and_deleted(self, session):
        from google_classroom_api import Classroom
        cls, course = Classroom(session), int(COURSE_ID)
        text = f"gca live announcement {int(time.time())}"
        made = cls.create_announcement(course, text, publish=False)
        item_id = str(made["item_id"])
        try:
            assert any(d["item_id"] == item_id and d["text"] == text
                       for d in cls.announcements(course, drafts=True))
            assert all(a["item_id"] != item_id for a in cls.announcements(course)), "a draft is not in the feed"
        finally:
            cls.delete_announcement(course, int(item_id))
        assert all(d["item_id"] != item_id for d in cls.announcements(course, drafts=True))

    def test_draft_grade_is_set_read_back_and_cleared(self, session):
        """Needs a published assignment and a student in the test class. Draft grades
        are visible to teachers only; the cell is left empty afterwards."""
        from google_classroom_api import Classroom
        cls, course = Classroom(session), int(COURSE_ID)
        published = [a for a in cls.assignments(course) if a["state"] == cw.STATE_PUBLISHED]
        students = cls.students(course)
        if not (published and students):
            pytest.skip("the test class needs a published assignment and a student")
        item, student = int(published[0]["item_id"]), students[0]["user_id"]
        try:
            assert cls.set_draft_grade(course, item, student, 6)["draft_grade"] == 6
            mine = [s for s in cls.submissions(course, item) if s["student_id"] == student]
            assert mine and mine[0]["draft_grade"] == 6
        finally:
            assert cls.clear_draft_grade(course, item, student)["draft_grade"] is None
        mine = [s for s in cls.submissions(course, item) if s["student_id"] == student]
        assert mine and mine[0]["draft_grade"] is None and mine[0]["grade_history"]

    def test_question_drafts_of_both_types_are_created_changed_listed_and_deleted(self, session):
        from google_classroom_api import Classroom
        cls, course = Classroom(session), int(COURSE_ID)
        stamp = int(time.time())
        short = str(cls.create_question(course, f"gca live short {stamp}", instructions="One sentence.",
                                        publish=False)["item_id"])
        choice = str(cls.create_question(course, f"gca live choice {stamp}", choices=["A", "B"],
                                         publish=False)["item_id"])
        try:
            rows = {q["item_id"]: q for q in cls.questions(course)}
            assert rows[short]["choices"] is None and rows[short]["text"] == "One sentence."
            assert rows[choice]["choices"] == ["A", "B"] and rows[choice]["state"] == cw.STATE_DRAFT
            cls.update_question(course, int(short), f"gca live short {stamp}", choices=["yes", "no"])
            assert {q["item_id"]: q for q in cls.questions(course)}[short]["choices"] == ["yes", "no"]
        finally:
            cls.delete_question(course, int(short))
            cls.delete_question(course, int(choice))
        assert not {short, choice} & {q["item_id"] for q in cls.questions(course)}

    def test_a_refused_write_raises_and_changes_nothing(self, session):
        """A delete whose question block has the wrong type is answered with HTTP 200
        and an error status; the library must not report that as success."""
        web, course = ClassroomWeb(session), int(COURSE_ID)
        made = web.create_question(course, f"gca live refused {int(time.time())}", choices=["A", "B"])
        item = int(made["item_id"])
        try:
            with pytest.raises(cw.StreamItemRejected):
                web.write_item("F7Tqub", cw.delete_arguments(course, item, cw.KIND_QUESTION))
            assert any(r["item_id"] == str(item) for r in web.list_classwork(course)), "refused, so still there"
        finally:
            web.delete_question(course, item)
        assert all(r["item_id"] != str(item) for r in web.list_classwork(course))

    def test_topic_is_renamed_and_deleted(self, session):
        from google_classroom_api import Classroom
        cls, course = Classroom(session), int(COURSE_ID)
        name = f"gca live topic {int(time.time())}"
        topic_id = str(cls.ensure_topic(course, name)["topic_id"])
        try:
            cls.rename_topic(course, topic_id, name + " renamed")
            assert {str(t["topic_id"]): t["name"] for t in cls.topics(course)}[topic_id] == name + " renamed"
        finally:
            cls.delete_topic(course, topic_id)
        assert topic_id not in {str(t["topic_id"]) for t in cls.topics(course)}

    @pytest.mark.skipif(not FORM_ID, reason="set GCA_LIVE_FORM_ID to the file id of a scratch form")
    def test_a_form_is_attached_by_its_file_link_and_its_public_link_is_refused(self, session):
        from google_classroom_api import Classroom
        cls, course = Classroom(session), int(COURSE_ID)
        web = ClassroomWeb(session)
        file_link = f"https://docs.google.com/forms/d/{FORM_ID}/edit"
        made = cls.create_assignment(course, f"gca live form {int(time.time())}", form_url=file_link,
                                     publish=False)
        item_id = str(made["item_id"])
        try:
            section = web.call("dpT4Vd", [[100, None, 2, 0], [course], None, 1, 2, cw.READ_MASKS])
            entry = next(e for e in section[2] if str(e[1][0][0][0]) == item_id)
            assert entry[1][0][9] == [cw.STATE_DRAFT] and len(entry[1][0][27][0][4]) == 1, "one attachment kept"
        finally:
            cls.delete_assignment(course, int(item_id))

        public_link = web.resolve_link(file_link)["url"]
        assert "/forms/d/e/" in public_link
        before = {a["item_id"] for a in cls.assignments(course)}
        with pytest.raises(WebProtocolError):
            cls.create_assignment(course, "must not stay", form_url=public_link, publish=False)
        assert {a["item_id"] for a in cls.assignments(course)} == before, "the half-made draft was removed"

    def test_an_update_keeps_what_is_not_passed(self, session):
        from datetime import datetime, timedelta, timezone
        from google_classroom_api import Classroom
        cls, course = Classroom(session), int(COURSE_ID)
        due = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=7)
        made = cls.create_assignment(course, f"gca live keep {int(time.time())}", instructions="Keep me.",
                                     points=7, topic="cfb live topic", due=due,
                                     link_urls=["https://example.com/"], publish=False)
        item_id = made["item_id"]
        topic_id = str(cls.ensure_topic(course, "cfb live topic")["topic_id"])
        try:
            cls.update_assignment(course, item_id, made["title"] + " (renamed)")
            row = cls.item(course, item_id)
            assert row["title"].endswith("(renamed)") and row["text"] == "Keep me." and row["points"] == 7
            assert row["due"] == due and row["due_has_time"] is True and row["topic_id"] == topic_id
            assert len(row["attachment_ids"]) == 1 and row["state"] == cw.STATE_DRAFT

            cls.update_assignment(course, item_id, points=9, topic=None, due=None)
            row = cls.item(course, item_id)
            assert row["points"] == 9 and row["topic_id"] is None and row["due"] is None
            assert row["title"].endswith("(renamed)") and row["text"] == "Keep me."
            assert len(row["attachment_ids"]) == 1
        finally:
            cls.delete_assignment(course, item_id)
        with pytest.raises(LookupError):
            cls.item(course, item_id)

    def test_deleting_a_topic_keeps_the_posts_under_it(self, session):
        from google_classroom_api import Classroom
        cls, course = Classroom(session), int(COURSE_ID)
        name = f"gca live topic with a post {int(time.time())}"
        made = cls.create_assignment(course, name, topic=name, publish=False)
        topic_id = cls.item(course, made["item_id"])["topic_id"]
        try:
            assert topic_id
            cls.delete_topic(course, topic_id)
            assert cls.item(course, made["item_id"])["topic_id"] is None
        finally:
            cls.delete_assignment(course, made["item_id"])

    def test_lists_fetched_in_small_pages_equal_the_lists_fetched_at_once(self, session):
        from google_classroom_api import Classroom
        whole, paged, course = Classroom(session), Classroom(session), int(COURSE_ID)
        made = [whole.create_assignment(course, f"gca live paging {n} {int(time.time())}", publish=False)["item_id"]
                for n in range(3)]
        try:
            everything = whole.classwork(course)
            calls = []
            original = paged._c.call
            paged._c.call = lambda rpc, *a, **k: (calls.append(rpc), original(rpc, *a, **k))[1]
            paged._c.page_size = 2
            assert paged.classwork(course) == everything
            assert calls.count("dpT4Vd") > len(whole.topics(course)) + 1, "the section really took several calls"
        finally:
            for item in made:
                whole.delete_assignment(course, item)

    def test_the_question_switches_are_set_changed_alone_and_read_back(self, session):
        from google_classroom_api import Classroom
        cls, course = Classroom(session), int(COURSE_ID)
        made = cls.create_question(course, f"gca live switches {int(time.time())}", show_classmates=False,
                                   allow_edit=True, publish=False)
        try:
            row = cls.item(course, made["item_id"])
            assert (row["show_classmates"], row["allow_edit"]) == (False, True)
            cls.update_question(course, made["item_id"], show_classmates=True)
            row = cls.item(course, made["item_id"])
            assert (row["show_classmates"], row["allow_edit"]) == (True, True), "the other switch is kept"
        finally:
            cls.delete_question(course, made["item_id"])

    @pytest.mark.skipif(not DRIVE_FILE, reason="set GCA_LIVE_DRIVE_FILE to the link of a file in the teacher's Drive")
    def test_a_drive_file_is_attached_and_its_share_mode_changed(self, session):
        from google_classroom_api import Classroom
        cls, course = Classroom(session), int(COURSE_ID)
        made = cls.create_assignment(course, f"gca live drive file {int(time.time())}",
                                     drive_files=[(DRIVE_FILE, "copy")], publish=False)
        try:
            (attachment,) = cls.item(course, made["item_id"])["attachment_ids"]
            modes = {share: cls._c.set_share_mode(course, int(made["item_id"]), int(attachment), DRIVE_FILE, share)
                     for share in ("edit", "view", "copy")}
            assert modes == {"edit": 3, "view": 2, "copy": 1}
        finally:
            cls.delete_assignment(course, made["item_id"])
        with pytest.raises(WebProtocolError):
            cls.create_assignment(course, "must not stay", drive_files=["https://example.com/not-a-drive-file"],
                                  publish=False)
        assert all(a["title"] != "must not stay" for a in cls.assignments(course))

    @pytest.mark.skipif(not PUBLISH, reason="publishing notifies the class's students; set GCA_LIVE_PUBLISH=1 "
                                            "only for a class that has no real students")
    def test_drafts_of_every_kind_are_published_as_they_are_and_deleted(self, session):
        from google_classroom_api import Classroom
        cls, course = Classroom(session), int(COURSE_ID)
        stamp = int(time.time())
        drafts = {
            "assignment": cls.create_assignment(course, f"gca live publish a {stamp}", points=5,
                                                link_urls=["https://example.com/"], publish=False),
            "material": cls.create_material(course, f"gca live publish m {stamp}", description="Read this.",
                                            link_urls=["https://example.com/"], publish=False),
            "question": cls.create_question(course, f"gca live publish q {stamp}", choices=["A", "B"],
                                            publish=False),
            "announcement": cls.create_announcement(course, f"gca live publish n {stamp}", publish=False),
        }
        delete = {"assignment": cls.delete_assignment, "material": cls.delete_material,
                  "question": cls.delete_question, "announcement": cls.delete_announcement}
        try:
            for kind, draft in drafts.items():
                before = cls.item(course, draft["item_id"])
                assert before["state"] == cw.STATE_DRAFT and before["kind"] == kind
                assert cls.publish(course, draft["item_id"])["state"] == cw.STATE_PUBLISHED
                after = cls.item(course, draft["item_id"])
                assert after["state"] == cw.STATE_PUBLISHED
                for field in ("title", "text", "points", "attachment_ids"):
                    assert after[field] == before[field], (kind, field)
                assert after.get("choices") == before.get("choices")
            posted = {a["item_id"] for a in cls.announcements(course)}
            assert drafts["announcement"]["item_id"] in posted
        finally:
            for kind, draft in drafts.items():
                delete[kind](course, draft["item_id"])
        for draft in drafts.values():
            with pytest.raises(LookupError):
                cls.item(course, draft["item_id"])


@pytest.mark.skipif(not (COURSE_ID and PUBLISH and STUDENT_ACCOUNT),
                    reason="set GCA_LIVE_COURSE_ID, GCA_LIVE_PUBLISH=1 and GCA_LIVE_STUDENT_ACCOUNT=<n> "
                           "(a test student of that class, signed in in the same browser)")
class TestTeacherAndStudent:
    """The whole loop on the real server: the teacher publishes, the student does the work,
    the teacher reads it and returns it with a grade, the student sees the grade."""

    @pytest.fixture()
    def pair(self, session):
        from google_classroom_api import Classroom
        teacher = Classroom(session)
        student = Classroom(WebSession.from_cookie_file(COOKIES), account=int(STUDENT_ACCOUNT))
        assert student.me()["user_id"] in {s["user_id"] for s in teacher.students(int(COURSE_ID))}
        assert student.me()["email"] != teacher.me()["email"]
        return teacher, student

    @staticmethod
    def wait_for_record(teacher, item_id):
        for _ in range(10):  # the student's record appears a second or two after publishing
            if teacher.submissions(int(COURSE_ID), item_id):
                return
            time.sleep(1)
        raise AssertionError("no submission record appeared")

    def test_assignment_is_turned_in_taken_back_and_returned_with_a_grade(self, pair):
        teacher, student = pair
        course, sid = int(COURSE_ID), student.me()["user_id"]
        item = teacher.create_assignment(course, f"gca live loop {int(time.time())}", points=10)["item_id"]

        def seen():
            return next(s for s in teacher.submissions(course, item) if s["student_id"] == sid)
        try:
            self.wait_for_record(teacher, item)
            assert student.my_submission(course, item)["state"] == "assigned"
            assert student.turn_in(course, item)["state"] == "turned_in" and seen()["state"] == "turned_in"
            assert student.unsubmit(course, item)["state"] == "unsubmitted" and seen()["state"] == "unsubmitted"
            assert student.turn_in(course, item)["turned_in_ms"]

            teacher.set_draft_grade(course, item, sid, 7)
            assert student.my_submission(course, item)["grade"] is None, "a draft grade is the teacher's only"
            returned = teacher.return_work(course, item, sid)
            assert (returned["state"], returned["grade"]) == ("returned", 7)
            mine = student.my_submission(course, item)
            assert (mine["state"], mine["grade"]) == ("returned", 7)
        finally:
            teacher.delete_assignment(course, item)

    def test_answers_to_both_kinds_of_question_reach_the_teacher(self, pair):
        teacher, student = pair
        course, sid, stamp = int(COURSE_ID), student.me()["user_id"], int(time.time())
        short = teacher.create_question(course, f"gca live loop short {stamp}", points=5)["item_id"]
        choice = teacher.create_question(course, f"gca live loop choice {stamp}", choices=["2/4", "2/3"],
                                         points=5)["item_id"]
        try:
            self.wait_for_record(teacher, choice)
            assert student.answer_question(course, short, "A sentence.")["answer"] == "A sentence."
            with pytest.raises(ValueError):
                student.answer_question(course, choice, "not offered")
            assert student.my_submission(course, choice)["state"] == "assigned"
            assert student.answer_question(course, choice, "2/3")["answer"] == "2/3"

            answers = {q: next(s for s in teacher.submissions(course, q) if s["student_id"] == sid)
                       for q in (short, choice)}
            assert (answers[short]["answer"], answers[short]["state"]) == ("A sentence.", "turned_in")
            assert (answers[choice]["answer"], answers[choice]["answer_type"]) == ("2/3", 2)
            assert teacher.question_summary(course, choice) == {"2/4": 0, "2/3": 1}
            assert teacher.return_work(course, short, sid, grade=4)["grade"] == 4
            assert student.my_submission(course, short)["grade"] == 4
        finally:
            teacher.delete_question(course, short)
            teacher.delete_question(course, choice)

    def test_the_student_attaches_a_link_and_a_new_doc_and_the_teacher_reads_them(self, pair):
        """Leaves one empty Google Doc in the test student's Drive."""
        teacher, student = pair
        course, sid = int(COURSE_ID), student.me()["user_id"]
        item = teacher.create_assignment(course, f"gca live attach {int(time.time())}", points=10)["item_id"]
        try:
            self.wait_for_record(teacher, item)
            student.add_link(course, item, "https://example.com/live-link")
            both = student.add_new_doc(course, item)["attachments"]
            assert [a["kind"] for a in both] == ["link", "drive_file"]
            assert both[0]["url"] == "https://example.com/live-link" and both[1]["drive_id"]

            left = student.remove_attachment(course, item, both[0]["attachment_id"])["attachments"]
            assert [a["attachment_id"] for a in left] == [both[1]["attachment_id"]]
            assert student.turn_in(course, item)["state"] == "turned_in"

            seen = next(s for s in teacher.submissions(course, item) if s["student_id"] == sid)
            assert seen["state"] == "turned_in"
            assert [(a["kind"], a["drive_id"]) for a in seen["attachments"]] == [("drive_file", both[1]["drive_id"])]
            assert "docs.google.com/document" in seen["attachments"][0]["url"]
        finally:
            teacher.delete_assignment(course, item)

    def test_a_file_already_in_the_students_drive_is_attached_by_its_id(self, pair):
        """Leaves one empty Google Doc in the test student's Drive."""
        teacher, student = pair
        course, stamp = int(COURSE_ID), int(time.time())
        first = teacher.create_assignment(course, f"gca live drive a {stamp}", points=1)["item_id"]
        second = teacher.create_assignment(course, f"gca live drive b {stamp}", points=1)["item_id"]
        try:
            self.wait_for_record(teacher, second)
            doc = student.add_new_doc(course, first)["attachments"][0]     # never turned in: still the student's
            attached = student.add_drive_file(course, second, doc["drive_id"])["attachments"]
            assert [(a["kind"], a["drive_id"]) for a in attached] == [("drive_file", doc["drive_id"])]
            assert attached[0]["title"] and attached[0]["mime_type"]
            assert student.my_submission(course, second)["attachments"][0]["drive_id"] == doc["drive_id"]

            assert student.turn_in(course, second)["state"] == "turned_in"
            with pytest.raises(WebProtocolError):                           # no more attachments once turned in
                student.add_link(course, second, "https://example.com/late")
        finally:
            teacher.delete_assignment(course, first)
            teacher.delete_assignment(course, second)

    def test_private_and_class_comments_go_both_ways_and_are_deleted(self, pair):
        teacher, student = pair
        course, sid, tid = int(COURSE_ID), student.me()["user_id"], teacher.me()["user_id"]
        item = teacher.create_assignment(course, f"gca live comments {int(time.time())}", points=1)["item_id"]
        try:
            self.wait_for_record(teacher, item)
            mine = student.add_private_comment(course, item, "From the student.")
            teacher.add_private_comment(course, item, "From the teacher.", student_id=sid)
            for seen in (teacher.private_comments(course, item, sid), student.private_comments(course, item)):
                assert [(c["author_id"], c["text"]) for c in seen] == [
                    (tid, "From the teacher."), (sid, "From the student.")], "newest first, for both sides"
            assert student.delete_private_comment(course, item, mine["comment_id"])["deleted"] is True
            assert [c["text"] for c in student.private_comments(course, item)] == ["From the teacher."]
            kept = teacher.private_comments(course, item, sid, include_deleted=True)
            assert sorted((c["text"], c["deleted"]) for c in kept) == [
                ("From the student.", True), ("From the teacher.", False)], "a teacher still sees deleted ones"

            by_student = student.add_class_comment(course, item, "Class comment by the student.")
            by_teacher = teacher.add_class_comment(course, item, "Class comment by the teacher.")
            assert [c["comment_id"] for c in student.class_comments(course, item)] == [
                by_teacher["comment_id"], by_student["comment_id"]]
            with pytest.raises(WebProtocolError):     # a student may not delete the teacher's comment
                student.delete_class_comment(course, item, by_teacher["comment_id"])
            teacher.delete_class_comment(course, item, by_student["comment_id"])   # a teacher may delete a student's
            assert [c["text"] for c in teacher.class_comments(course, item)] == ["Class comment by the teacher."]
        finally:
            teacher.delete_assignment(course, item)

    def test_new_slides_sheet_and_drawing_are_created_and_attached(self, pair):
        """Leaves three empty Google files in the test student's Drive."""
        teacher, student = pair
        course = int(COURSE_ID)
        item = teacher.create_assignment(course, f"gca live new files {int(time.time())}", points=1)["item_id"]
        try:
            self.wait_for_record(teacher, item)
            for kind, where in (("slides", "presentation"), ("sheet", "spreadsheets"), ("drawing", "drawings")):
                made = student.add_new_file(course, item, kind)["attachments"][-1]
                assert made["kind"] == "drive_file" and made["drive_id"] and f"docs.google.com/{where}/" in made["url"]
            assert len(student.my_submission(course, item)["attachments"]) == 3
        finally:
            teacher.delete_assignment(course, item)

    def test_several_returns_are_sent_one_by_one_because_one_request_for_two_is_refused(self, pair):
        teacher, student = pair
        course, sid, stamp = int(COURSE_ID), student.me()["user_id"], int(time.time())
        first = teacher.create_assignment(course, f"gca live return a {stamp}", points=10)["item_id"]
        second = teacher.create_assignment(course, f"gca live return b {stamp}", points=10)["item_id"]
        try:
            self.wait_for_record(teacher, second)
            student.turn_in(course, first)
            student.turn_in(course, second)
            entries = [cw.return_arguments(course, int(i), int(sid), g)[1][0] for i, g in ((first, 7), (second, None))]
            with pytest.raises(WebProtocolError):
                teacher._c.call("CVt8yf", [[3], entries, cw._GRADE_READ_MASK])
            assert [student.my_submission(course, i)["state"] for i in (first, second)] == ["turned_in"] * 2
            done = teacher.return_work_many(course, first, {sid: 7})
            assert [(d["state"], d["grade"]) for d in done] == [("returned", 7)]
            assert student.my_submission(course, first)["grade"] == 7
        finally:
            teacher.delete_assignment(course, first)
            teacher.delete_assignment(course, second)

    def test_the_teacher_cannot_turn_work_in_for_the_student(self, pair):
        teacher, student = pair
        course, sid = int(COURSE_ID), student.me()["user_id"]
        item = teacher.create_assignment(course, f"gca live loop refusal {int(time.time())}", points=1)["item_id"]
        try:
            self.wait_for_record(teacher, item)
            with pytest.raises(WebProtocolError):
                teacher._c._write_submission(cw.turn_in_arguments(course, int(item), int(sid)))
            assert student.my_submission(course, item)["state"] == "assigned"
        finally:
            teacher.delete_assignment(course, item)

    def test_an_account_number_nobody_is_signed_in_under_is_refused(self, session):
        from google_classroom_api import Classroom
        with pytest.raises(WebProtocolError):
            Classroom(WebSession.from_cookie_file(COOKIES), account=9).courses()


@pytest.mark.skipif(not RENEW, reason="renewing changes the session token and rewrites GCA_COOKIE_FILE with the "
                                      "newest cookies; set GCA_LIVE_RENEW=1 to allow it")
class TestKeepAlive:
    """Each test works on a copy and puts the copy back, so the newest token ends up in GCA_COOKIE_FILE."""

    @pytest.fixture()
    def copy(self, tmp_path):
        path = str(tmp_path / "gca-cookies.txt")
        shutil.copyfile(COOKIES, path)
        an_hour_ago = time.time() - 3600
        os.utime(path, (an_hour_ago, an_hour_ago))      # "not renewed for an hour"
        yield path
        shutil.copyfile(path, COOKIES)

    def test_keep_alive_renews_a_file_left_alone_for_a_while_and_not_one_renewed_a_moment_ago(self, copy):
        from google_classroom_api import Classroom
        first = Classroom.from_cookie_file(copy, keep_alive=True)
        assert os.path.getmtime(copy) < time.time() - 3000, "nothing is sent, so nothing is renewed, before the first call"
        assert "@" in first.me()["email"]
        written = os.path.getmtime(copy)
        assert written > time.time() - 120, "the renewal ran before the first request and the cookies were saved"
        assert "@" in Classroom.from_cookie_file(copy).me()["email"], "what was saved is a complete session"
        Classroom.from_cookie_file(copy, keep_alive=True).me()
        assert os.path.getmtime(copy) == written, "renewed a moment ago, so not again"

    def test_the_renew_command_saves_the_file_and_reports_signed_in(self, copy):
        from google_classroom_api import renew
        said = []
        assert renew.main([copy], say=said.append) == 0
        assert len(said) == 1 and "signed in" in said[0]
        assert os.path.getmtime(copy) > time.time() - 120

    def test_a_reader_of_the_shared_file_survives_two_renewals_and_a_cut_off_copy_does_not(self, copy):
        # Slow on purpose: Google refuses a renewal less than about a minute after the last one.
        import http.cookiejar

        from google_classroom_api import Classroom, ReauthRequired
        reader = Classroom.from_cookie_file(copy)               # never renews, only follows the file
        assert reader.courses()
        jar = http.cookiejar.MozillaCookieJar(copy)
        jar.load(ignore_discard=True, ignore_expires=True)
        cut_off = Classroom(WebSession(jar))                    # the same cookies, with no file to follow
        issued = 0
        for attempt in range(6):
            issued += WebSession.from_cookie_file(copy, save_back=True).renew()
            if issued == 2:
                break
            time.sleep(62)
        assert issued == 2, "two renewals were issued"
        assert reader.courses(), "the reader took the renewed cookies from the file"
        with pytest.raises(ReauthRequired):
            cut_off.courses()                                   # two renewals behind: signed out

    def test_the_renew_command_reports_cookies_google_does_not_know_as_signed_out(self, tmp_path):
        import http.cookiejar

        from google_classroom_api import renew
        jar = http.cookiejar.MozillaCookieJar(COOKIES)
        jar.load(ignore_discard=True, ignore_expires=True)
        for cookie in jar:
            cookie.value = "not-a-session"
        path = str(tmp_path / "unknown-cookies.txt")
        jar.save(path, ignore_discard=True, ignore_expires=True)
        said = []
        assert renew.main([path], say=said.append) == 1
        assert "signed out" in said[0]
