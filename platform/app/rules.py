"""Rules page: standing rules the assistant always follows.

Rules are never really deleted: delete, edit and replace only deactivate the old row, with the reason and the row
that replaced it, so it can be restored from History. Every change rewrites the assistant prompts (write_workspace).
"""
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .db import q, q1
from .i18n import N_, tr

router = APIRouter()
REASONS = {"deleted": N_("deleted"), "edited": N_("edited"), "replaced": N_("replaced by a new one"), "reverted": N_("withdrawn when an older version was restored"), "": N_("deactivated")}


def _auth():
    from .main import page_auth, tpl
    return page_auth, tpl


def _done(msg, anchor=""):
    from .assistant import write_workspace
    write_workspace()  # rules live in the prompts: effective from the next message
    return RedirectResponse(f"/rules?msg={quote(msg)}{anchor}", status_code=303)


def end_rule(rid, reason, by="page", replaced_by=None):
    q("""UPDATE user_rules SET active=false, ended_at=now(), end_reason=%s, ended_by=%s, replaced_by=%s
         WHERE id=%s AND active""", (reason, by, replaced_by, rid))


@router.get("/rules", response_class=HTMLResponse)
def rules_page(request: Request, msg: str = "", edit: int = 0):
    page_auth, tpl = _auth()
    page_auth(request)
    active = q("""SELECT r.*, (SELECT o.id FROM user_rules o WHERE o.replaced_by = r.id ORDER BY o.ended_at DESC LIMIT 1) AS replaces
                  FROM user_rules r WHERE active ORDER BY id""")
    history = q("SELECT * FROM user_rules WHERE NOT active ORDER BY ended_at DESC NULLS LAST, id DESC LIMIT 200")
    return tpl.TemplateResponse(request, "rules.html", {"active": active, "history": history, "msg": msg, "edit": edit,
                                                        "REASONS": REASONS, "help": "rules"})


@router.post("/rules/add")
def rules_add(request: Request, text: str = Form(...)):
    _auth()[0](request)
    text = text.strip()[:1000]
    if not text:
        return RedirectResponse("/rules?msg=" + quote(tr("A rule cannot be empty")), status_code=303)
    if q1("SELECT 1 FROM user_rules WHERE active AND text = %s", (text,)):
        return RedirectResponse("/rules?msg=" + quote(tr("That exact rule already exists")), status_code=303)
    q("INSERT INTO user_rules(text) VALUES (%s)", (text,))
    return _done(tr("Rule added"))


@router.post("/rules/{rid}/edit")
def rules_edit(request: Request, rid: int, text: str = Form(...)):
    _auth()[0](request)
    text = text.strip()[:1000]
    old = q1("SELECT * FROM user_rules WHERE id=%s AND active", (rid,))
    if not old:
        return RedirectResponse("/rules?msg=" + quote(tr("That rule is gone; refresh the page")), status_code=303)
    if not text or text == old["text"]:
        return RedirectResponse("/rules", status_code=303)
    new = q1("INSERT INTO user_rules(text) VALUES (%s) RETURNING id", (text,))
    end_rule(rid, "edited", replaced_by=new["id"])
    return _done(tr("Changed (old version #{id} moved to History)", id=rid), f"#r{new['id']}")


@router.post("/rules/{rid}/delete")
def rules_delete(request: Request, rid: int):
    _auth()[0](request)
    end_rule(rid, "deleted")
    return _done(tr("Deleted. You can restore it from History below."))


@router.post("/rules/{rid}/restore")
def rules_restore(request: Request, rid: int):
    _auth()[0](request)
    old = q1("SELECT * FROM user_rules WHERE id=%s AND NOT active", (rid,))
    if not old:
        return RedirectResponse("/rules", status_code=303)
    # restoring an old version withdraws the rule that replaced it, so both are never active
    if old["replaced_by"]:
        end_rule(old["replaced_by"], "reverted", replaced_by=rid)
    q("UPDATE user_rules SET active=true, ended_at=NULL, end_reason=NULL, ended_by=NULL, replaced_by=NULL, updated_at=now() WHERE id=%s", (rid,))
    return _done(tr("Restored #{id}", id=rid), f"#r{rid}")
