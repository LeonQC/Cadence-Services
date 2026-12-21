"""Issue reactions scoped to the viewer's workspace and team membership."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, case
from sqlalchemy.exc import IntegrityError

import deps
from models import IssueReaction
from routers.issues import issue_or_none

router = APIRouter(prefix="/api/issues/{identifier}/reactions")
EMOJI = "👍 👎 ❤️ 🎉 🚀 👀 ✅ 🔥 😄 😂 🙌 👏 💯 🤔 💡 🙏 😍 😮 😢 😅 🥳 🤝 💪 🫡 🐛 ⚡ ⭐ 🎯".split()


def summary(db, issue_id, user_id):
    rows = db.query(IssueReaction.emoji, func.count(),
                    func.max(case((IssueReaction.user_id == user_id, 1), else_=0))
                    ).filter_by(issue_id=issue_id).group_by(IssueReaction.emoji)
    return {"options": EMOJI, "reactions": [
        {"emoji": emoji, "count": count, "mine": bool(mine)}
        for emoji, count, mine in sorted(rows, key=lambda row: EMOJI.index(row[0]))
    ]}


@router.get("")
def reactions(identifier: str, ctx: deps.Context = Depends(deps.require_workspace)):
    issue = issue_or_none(ctx, identifier)
    if not issue:
        raise HTTPException(404, "Issue not found")
    return summary(ctx.db, issue.id, ctx.user.id)


@router.put("/{emoji}")
def set_reaction(identifier: str, emoji: str, active: bool,
                 ctx: deps.Context = Depends(deps.require_workspace)):
    issue = issue_or_none(ctx, identifier)
    if not issue:
        raise HTTPException(404, "Issue not found")
    if emoji not in EMOJI:
        raise HTTPException(422, "Unsupported reaction")
    db = ctx.db
    issue_id, user_id = issue.id, ctx.user.id
    key = dict(issue_id=issue_id, user_id=user_id, emoji=emoji)
    if not active:
        db.query(IssueReaction).filter_by(**key).delete()
    elif not db.get(IssueReaction, key):
        db.add(IssueReaction(**key))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if not active or not db.get(IssueReaction, key):
            raise
    return summary(db, issue_id, user_id)
