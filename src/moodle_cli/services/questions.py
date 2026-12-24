"""One read-only Moodle review per teacher question. No profile or disk access."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date, datetime, time
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from moodle_cli.client.exceptions import MoodleError
from moodle_cli.services.base import BaseService

Row = dict[str, Any]
TEACHERS = {"editingteacher", "teacher", "manager"}
LIMITS = {
    "attention": "A student wrote last. This is a candidate for review. "
    "Check the thread before replying. Deadlines are assignment due dates.",
    "changes": "Post creation and submission modification dates are inclusive. "
    "This is the current state, not a history of every edit.",
    "missing": "Visible enrolled students without an individual submitted attempt. "
    "Drafts are separate. Group work, personal extensions and exemptions are outside this comparison.",
}
# A refusal, incomplete response or malformed field must never masquerade as zero.
UNREADABLE = (MoodleError, PermissionError, ValueError, KeyError, TypeError, OSError)


def rows(data: Any, field: str | None = None) -> list[Row]:
    if field:
        if not isinstance(data, dict) or data.get("warnings"):
            raise ValueError("Incomplete Moodle response")
        data = data[field]
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise ValueError("Missing Moodle records")
    return data


def identifier(value: Any) -> int:
    if isinstance(value, bool) or not str(value).isdecimal() or int(value) < 1:
        raise ValueError("Invalid Moodle identifier")
    return int(value)


def role_names(profile: Row) -> set[str]:
    return {role["shortname"] for role in rows(profile["roles"])}


class CourseQuestions(BaseService):
    """Use a fresh instance per command. Only identifiers learned in scope are followed."""

    def review(
        self,
        question: str,
        *,
        course: Iterable[int] = (),
        all_courses: bool = False,
        assignment: int | None = None,
        since: str | None = None,
        tz: str = "Europe/Madrid",
        owner_id: int | None = None,
        authorize: Callable[[int], Any] | None = None,
    ) -> Row:
        selected = list(dict.fromkeys(identifier(i) for i in course))
        if bool(selected) == all_courses:
            raise ValueError("Choose --course (repeatable) or --all-courses")
        if question not in LIMITS or (assignment is not None and question != "missing"):
            raise ValueError("Invalid Moodle question")
        try:
            self.zone = ZoneInfo(tz)
            self.start = int(datetime.combine(date.fromisoformat(since), time(), self.zone).timestamp()) if since else 0
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Use a date in YYYY-MM-DD and an IANA time zone") from None
        if question == "changes" and not since:
            raise ValueError("Supply --since YYYY-MM-DD")
        self.question = question
        self.assignment = identifier(assignment) if assignment is not None else None
        self.now = int(datetime.now(self.zone).timestamp())
        self.until = monotonic() + 85
        self.remaining = 400
        result: Row = {
            "question": question,
            "limitations": LIMITS[question],
            "courses": [],
            "unread": [],
            "status": "complete",
        }
        if since:
            result.update(since=since, timezone=tz)
        try:
            if owner_id is None:
                owner_id = identifier(self.read("core_webservice_get_site_info")["userid"])
            if all_courses or authorize is None:
                enrolled = {
                    identifier(r["id"]) for r in rows(self.read("core_enrol_get_users_courses", userid=owner_id))
                }
                if all_courses:
                    selected = sorted(enrolled)
            else:
                enrolled = set(selected)
        except UNREADABLE:
            return dict(result, status="partial", unread=["course enrolments"])
        for cid in selected:
            try:
                if cid not in enrolled:
                    raise PermissionError
                if authorize:
                    authorize(cid)
                else:
                    profile = rows(
                        self.read(
                            "core_user_get_course_user_profiles", userlist=[{"userid": owner_id, "courseid": cid}]
                        )
                    )
                    if len(profile) != 1 or identifier(profile[0]["id"]) != owner_id:
                        raise PermissionError
                    if not role_names(profile[0]) & TEACHERS:
                        raise PermissionError
            except UNREADABLE:
                result["unread"].append({"course_id": cid, "reason": "instructor access not verified"})
                continue
            report = self._course(cid)
            result["courses"].append(report)
            if report["unread"]:
                result["status"] = "partial"
        if result["unread"]:
            result["status"] = "partial"
        return result

    def read(self, function: str, **params: Any) -> Any:
        if self.remaining <= 0 or monotonic() >= self.until:
            raise ValueError("Read budget reached")
        self.remaining -= 1
        return self.call(function, **params)

    def _course(self, cid: int) -> Row:
        report: Row = {"course_id": cid, "unread": []}
        students: dict[int, str] | None = None
        if self.question != "changes":
            try:
                roster = rows(self.read("core_enrol_get_enrolled_users", courseid=cid))
                students = {
                    identifier(r["id"]): r.get("fullname", "")
                    for r in roster
                    if "student" in role_names(r) and not role_names(r) & TEACHERS
                }
            except UNREADABLE:
                report["unread"].append("student roster")
        if self.question != "missing" and (students is not None or self.question == "changes"):
            try:
                forums = rows(self.read("mod_forum_get_forums_by_courses", courseids=[cid]))
                report["reply_candidates" if students is not None else "posts"] = findings = []
                for forum in forums:
                    fid = identifier(forum["id"])
                    if identifier(forum["course"]) != cid:
                        raise ValueError
                    try:
                        findings.extend(self._forum(fid, students))
                    except UNREADABLE:
                        report["unread"].append(f"forum {fid}")
            except UNREADABLE:
                report["unread"].append("forums")
        if self.question == "missing" and students is None:
            return report
        try:
            courses = rows(self.read("mod_assign_get_assignments", courseids=[cid]), "courses")
            if len(courses) != 1 or identifier(courses[0]["id"]) != cid:
                raise ValueError
            assignments = rows(courses[0]["assignments"])
            report["assignments"] = []
            for item in assignments:
                aid = identifier(item["id"])
                if identifier(item["course"]) != cid:
                    raise ValueError
                if self.assignment is not None and self.assignment != aid:
                    continue
                entry: Row = {"assignment_id": aid, "name": item["name"]}
                report["assignments"].append(entry)
                try:
                    if self.question == "attention" and int(item["duedate"]) >= self.now:
                        entry["deadline"] = int(item["duedate"])
                    if self.question == "missing" and item["teamsubmission"]:
                        entry["excluded"] = "group assignment"
                        continue
                    self._submissions(entry, students)
                except UNREADABLE:
                    report["unread"].append(f"assignment {aid}")
            if self.assignment is not None and not report["assignments"]:
                report["unread"].append(f"assignment {self.assignment} outside visible inventory")
        except UNREADABLE:
            report["unread"].append("assignment inventory")
        return report

    def _forum(self, fid: int, students: dict[int, str] | None) -> list[Row]:
        findings: list[Row] = []
        seen: set[int] = set()
        page = 0
        while True:
            batch = rows(
                self.read("mod_forum_get_forum_discussions", forumid=fid, page=page, perpage=50, sortorder=1),
                "discussions",
            )
            if not batch:
                return findings
            for thread in batch:
                did = identifier(thread["discussion"])
                if did in seen or identifier(thread.get("forum", fid)) != fid:
                    raise ValueError
                seen.add(did)
                link = {"forum_id": fid, "discussion_id": did, "subject": thread["name"]}
                if students is not None:
                    uid = identifier(thread["usermodified"])
                    if uid in students:
                        findings.append(dict(link, student_id=uid, last_activity=thread["timemodified"]))
                elif int(thread["timemodified"]) >= self.start:
                    posts = rows(self.read("mod_forum_get_discussion_posts", discussionid=did), "posts")
                    if not posts:
                        raise ValueError
                    for post in posts:
                        if identifier(post["discussionid"]) != did:
                            raise ValueError
                        if int(post["timecreated"]) >= self.start:
                            findings.append(dict(link, post_id=identifier(post["id"]), created=post["timecreated"]))
            page += 1

    def _submissions(self, entry: Row, students: dict[int, str] | None) -> None:
        aid = entry["assignment_id"]
        response = self.read("mod_assign_get_submissions", assignmentids=[aid])
        if not isinstance(response, dict):
            raise ValueError
        # Moodle 4.5 returns warning 3 together with the verified empty list.
        warnings = rows(response.get("warnings", []))
        batches = rows(response["assignments"])
        if len(batches) != 1 or identifier(batches[0]["assignmentid"]) != aid:
            raise ValueError
        records = rows(batches[0]["submissions"])
        if warnings and (
            records
            or any(
                w.get("item") != "module" or w.get("itemid") != aid or str(w.get("warningcode")) != "3"
                for w in warnings
            )
        ):
            raise ValueError
        current = [r for r in records if r.get("latest", 1)]
        if self.question == "changes":
            entry["changes"] = [
                {"submission_id": identifier(r["id"]), "modified": r["timemodified"], "status": r["status"]}
                for r in current
                if r["status"] != "new" and int(r["timemodified"]) >= self.start
            ]
        elif self.question == "attention":
            entry["needs_grading"] = [
                {"submission_id": identifier(r["id"]), "user_id": r["userid"]}
                for r in current
                if r["status"] == "submitted" and r["gradingstatus"] == "notgraded"
            ]
        else:
            assert students is not None
            submitted = {identifier(r["userid"]) for r in current if r["status"] == "submitted"}
            drafts = {identifier(r["userid"]) for r in current if r["status"] == "draft"}
            missing = students.keys() - submitted
            for key, ids in (("missing", missing - drafts), ("drafts", missing & drafts)):
                entry[key] = [{"user_id": i, "name": students[i]} for i in sorted(ids)]
