from unittest.mock import Mock

import pytest

from moodle_cli.client.readonly import READ_ALLOWLIST
from moodle_cli.services.questions import CourseQuestions


def fixture(function, **kw):
    assert function in READ_ALLOWLIST
    if function == "core_webservice_get_site_info":
        return {"userid": 2}
    if function == "core_enrol_get_users_courses":
        return [{"id": 7}, {"id": 8}]
    if function == "core_user_get_course_user_profiles":
        role = "teacher" if kw["userlist"][0]["courseid"] == 7 else "student"
        return [{"id": 2, "roles": [{"shortname": role}]}]
    if function == "core_enrol_get_enrolled_users":
        assert kw["courseid"] == 7
        return [{"id": uid, "roles": [{"shortname": "student"}]} for uid in (30, 31, 32)]
    if function == "mod_forum_get_forums_by_courses":
        assert kw["courseids"] == [7]
        return [{"id": 9, "course": 7}]
    if function == "mod_forum_get_forum_discussions":
        return {
            "discussions": []
            if kw["page"]
            else [
                {"discussion": 41, "usermodified": 32, "name": "question", "timemodified": 1767225600},
                {"discussion": 42, "usermodified": 2, "name": "answer", "timemodified": 1700000000},
            ]
        }
    if function == "mod_forum_get_discussion_posts":
        assert kw["discussionid"] == 41
        return {"posts": [{"id": 44, "discussionid": 41, "timecreated": 1767225600}]}
    if function == "mod_assign_get_assignments":
        assert kw["courseids"] == [7]
        return {
            "courses": [
                {
                    "id": 7,
                    "assignments": [
                        {"course": 7, "id": 3, "teamsubmission": 0, "name": "Exam", "duedate": 4000000000},
                        {"course": 7, "id": 4, "teamsubmission": 1, "name": "Groups", "duedate": 0},
                    ],
                }
            ]
        }
    assert function == "mod_assign_get_submissions"
    aid = kw["assignmentids"][0]
    if aid == 4:
        return {
            "assignments": [{"assignmentid": aid, "submissions": []}],
            "warnings": [{"item": "module", "itemid": aid, "warningcode": "3"}],
        }
    return {
        "assignments": [
            {
                "assignmentid": 3,
                "submissions": [
                    {
                        "id": 1,
                        "userid": 30,
                        "timemodified": 1767225600,
                        "status": "submitted",
                        "gradingstatus": "notgraded",
                    },
                    {"id": 2, "userid": 31, "timemodified": 1700000000, "status": "draft"},
                ],
            }
        ]
    }


def review(name, handler=fixture, **kwargs):
    return CourseQuestions(Mock(call=handler)).review(name, **kwargs)


def test_all_courses_classifies_teacher_access_and_separates_drafts():
    result = review("missing", all_courses=True)
    assert result["status"] == "partial"
    assert [row["course_id"] for row in result["unread"]] == [8]
    (only,) = result["courses"]
    a, b = only["assignments"]
    assert a["missing"] == [{"user_id": 32, "name": ""}]
    assert a["drafts"] == [{"user_id": 31, "name": ""}]
    assert b["excluded"] == "group assignment"


def test_changes_use_the_inclusive_local_day_and_attention_only_reports_candidates():
    result = review("changes", course=[7, 7], since="2026-01-01", tz="UTC")
    assert result["status"] == "complete"
    (row,) = result["courses"]
    assert [p["post_id"] for p in row["posts"]] == [44]
    assert [s["submission_id"] for s in row["assignments"][0]["changes"]] == [1]
    row = review("attention", course=[7])["courses"][0]
    assert [p["discussion_id"] for p in row["reply_candidates"]] == [41]
    assert row["assignments"][0]["needs_grading"] == [{"user_id": 30, "submission_id": 1}]


def test_permission_failures_never_look_like_missing_work():
    def refused(function, **kwargs):
        if function == "mod_assign_get_submissions":
            return {"warnings": [{"warningcode": "1"}], "assignments": []}
        return fixture(function, **kwargs)

    result = review("missing", refused, course=[7], assignment=3)
    assert result["status"] == "partial"
    course = result["courses"][0]
    assert course["unread"] == ["assignment 3"]
    assert "missing" not in course["assignments"][0]


def test_course_proof_and_assignment_scope_are_required_before_class_reads():
    def reject(cid):
        raise PermissionError

    assert not review("missing", authorize=reject, owner_id=2, course=[999])["courses"]
    unknown = review("missing", course=[7], assignment=123)
    assert unknown["status"] == "partial" and not unknown["courses"][0]["assignments"]
    for args in ({}, {"course": [7], "all_courses": True}, {"course": [-1]}):
        with pytest.raises(ValueError):
            review("attention", **args)
    with pytest.raises(ValueError):
        review("changes", course=[7], since="today")
