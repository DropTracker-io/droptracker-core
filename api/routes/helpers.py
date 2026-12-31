from urllib.parse import quote, unquote

from utils.format import convert_from_ms, format_number
from api.core import get_db_session
from db import Player, PersonalBestEntry, NpcList, Drop, ItemList, CollectionLogEntry, Group
from db.models import ClipPost
from utils.plugin_urls import img_relative

# On-disk root for everything served under https://www.droptracker.io/img/
IMG_ROOT = "/store/droptracker/disc/static/assets/img/"


def _img_path(stored_path):
    """Relative path under /img/ for a stored screenshot, or None.

    The RuneLite plugin is not allowed to take URLs from API responses (Plugin
    Hub rule: every host it contacts must be hardcoded), so submissions carry the
    path and the plugin anchors it onto its own base. Absolute *_url keys are
    still emitted alongside for plugin versions predating that change.

    The column holds two shapes: current rows store the public URL already
    (which is why the ``.replace()`` below them is a no-op for those), while
    older rows store the on-disk path. Handle both — reading only the filesystem
    form silently yields no screenshot for every recent submission.
    """
    if not stored_path:
        return None
    value = str(stored_path).strip()
    relative = img_relative(value)
    if relative:
        return relative
    if value.startswith(IMG_ROOT):
        return value[len(IMG_ROOT):]
    if value.startswith("static/assets/img/"):
        return value[len("static/assets/img/"):]
    return None


def screenshot_path(stored):
    """Path of a screenshot under the CDN's ``dt_img/``, or None.

    New screenshots live there, not under ``/img/``, and that is an address the
    plugin holds itself from 6.1.59 on (DropTrackerUrls.SCREENSHOTS). Its own
    key: an older plugin would look for the path under ``/img/``.
    """
    from utils.image_storage import IMG_PREFIX, key_from_url

    key = key_from_url(str(stored)) if stored else None
    return unquote(key[len(IMG_PREFIX) + 1:]) if key else None


def video_links(submissions, db_session):
    """``{message_id: "guild/channel/message"}`` for posts that carry a video.

    The rendered video exists only in the clan's own Discord post
    (db.clip_videos), so the plugin links to the post and Discord decides who
    may watch it.
    """
    ids = {str(s.message_id) for s in submissions if s.message_id}
    if not ids:
        return {}
    try:
        rows = (
            db_session.query(ClipPost.message_id, ClipPost.channel_id, Group.guild_id)
            .join(Group, Group.group_id == ClipPost.group_id)
            .filter(ClipPost.group_id.in_({s.group_id for s in submissions}),
                    ClipPost.message_id.in_(ids),
                    ClipPost.status == "sent")
            .all()
        )
    except Exception as e:
        print(f"Could not look up submission videos: {e}")
        return {}
    return {str(m): f"{g}/{c}/{m}" for m, c, g in rows if g}


async def assemble_submission_data(submissions, db_session=None):
    local_session_created = False
    if not db_session:
        db_session = get_db_session()
        local_session_created = True
    final_submission_data = []
    drops = []
    pbs = []
    clogs = []
    try:
        videos = video_links(submissions, db_session)
        for submission in submissions:
            submission_data = {}
            if str(submission.message_id) in videos:
                submission_data["video_path"] = videos[str(submission.message_id)]
            submission_data["date_received"] = submission.date_added.isoformat()
            player = db_session.query(Player).filter(Player.player_id == submission.player_id).first()
            submission_data["player_name"] = player.player_name
            if submission.pb_id:
                sub_type = "pb"
            elif submission.drop_id:
                sub_type = "drop"
            elif submission.clog_id:
                sub_type = "clog"
            else:
                continue
            submission_data["submission_type"] = sub_type
            match (sub_type):
                case "pb":
                    if submission.pb_id not in pbs:
                        pbs.append(submission.pb_id)
                    else:
                        continue
                    pb_entry: PersonalBestEntry = db_session.query(PersonalBestEntry).filter(PersonalBestEntry.id == submission.pb_id).first()
                    raw_best_time = pb_entry.personal_best if (pb_entry.personal_best > 0 and pb_entry.personal_best < pb_entry.kill_time) else pb_entry.kill_time if pb_entry.kill_time > 0 else 0
                    if raw_best_time == 0:
                        continue
                    npc = db_session.query(NpcList).filter(NpcList.npc_id == pb_entry.npc_id).first()
                    submission_data["display_name"] = "Personal Best: " + convert_from_ms(raw_best_time)
                    submission_data["image_url"] = f"https://www.droptracker.io/img/npcdb/{pb_entry.npc_id}.png"
                    submission_data["image_path"] = f"npcdb/{pb_entry.npc_id}.png"
                    submission_data["source_name"] = npc.npc_name
                    if pb_entry.image_url:
                        submission_img_url = str(pb_entry.image_url)
                        submission_data["submission_image_url"] = submission_img_url.replace("/store/droptracker/disc/static/assets/img/", "https://www.droptracker.io/img/")
                        submission_data["submission_image_url"] = quote(submission_data["submission_image_url"], safe=':/?#[]@!$&\'()*+,;=')
                        cdn_path = screenshot_path(pb_entry.image_url)
                        if cdn_path:
                            submission_data["screenshot_path"] = cdn_path
                        relative = _img_path(pb_entry.image_url)
                        if relative:
                            submission_data["submission_image_path"] = relative
                    submission_data["data"] = [
                        {
                            "type": "best_time",
                            "time": convert_from_ms(raw_best_time),
                            "team_size": pb_entry.team_size,
                        }
                    ]
                case "drop":
                    if submission.drop_id not in drops:
                        drops.append(submission.drop_id)
                    else:
                        continue
                    drop_entry: Drop = db_session.query(Drop).filter(Drop.drop_id == submission.drop_id).first()
                    item = db_session.query(ItemList).filter(ItemList.item_id == drop_entry.item_id).first()
                    submission_data["image_url"] = f"https://www.droptracker.io/img/itemdb/{item.item_id}.png"
                    submission_data["image_path"] = f"itemdb/{item.item_id}.png"
                    npc = db_session.query(NpcList).filter(NpcList.npc_id == drop_entry.npc_id).first()
                    submission_data["source_name"] = npc.npc_name
                    submission_data["display_name"] = f"{item.item_name}"
                    drop_value = drop_entry.value * drop_entry.quantity
                    submission_data["value"] = format_number(drop_value)
                    if drop_entry.image_url:
                        submission_img_url = str(drop_entry.image_url)
                        submission_data["submission_image_url"] = submission_img_url.replace("/store/droptracker/disc/static/assets/img/", "https://www.droptracker.io/img/")
                        submission_data["submission_image_url"] = quote(submission_data["submission_image_url"], safe=':/?#[]@!$&\'()*+,;=')
                        cdn_path = screenshot_path(drop_entry.image_url)
                        if cdn_path:
                            submission_data["screenshot_path"] = cdn_path
                        relative = _img_path(drop_entry.image_url)
                        if relative:
                            submission_data["submission_image_path"] = relative
                    submission_data["data"] = [
                        {
                            "type": "item",
                            "value": format_number(drop_value),
                            "name": item.item_name,
                            "id": item.item_id,
                        }
                    ]
                case "clog":
                    if submission.clog_id not in clogs:
                        clogs.append(submission.clog_id)
                    else:
                        continue
                    clog_entry: CollectionLogEntry = db_session.query(CollectionLogEntry).filter(CollectionLogEntry.log_id == submission.clog_id).first()
                    item = db_session.query(ItemList).filter(ItemList.item_id == clog_entry.item_id).first()
                    submission_data["image_url"] = f"https://www.droptracker.io/img/itemdb/{item.item_id}.png"
                    submission_data["image_path"] = f"itemdb/{item.item_id}.png"
                    submission_data["source_name"] = item.item_name
                    submission_data["display_name"] = f"{item.item_name}"
                    if clog_entry.image_url:
                        submission_img_url = str(clog_entry.image_url)
                        submission_data["submission_image_url"] = submission_img_url.replace("/store/droptracker/disc/static/assets/img/", "https://www.droptracker.io/img/")
                        submission_data["submission_image_url"] = quote(submission_data["submission_image_url"], safe=':/?#[]@!$&\'()*+,;=')
                        cdn_path = screenshot_path(clog_entry.image_url)
                        if cdn_path:
                            submission_data["screenshot_path"] = cdn_path
                        relative = _img_path(clog_entry.image_url)
                        if relative:
                            submission_data["submission_image_path"] = relative
                    submission_data["data"] = [
                        {
                            "type": "clog_item",
                            "name": item.item_name,
                            "id": item.item_id,
                        }
                    ]
            final_submission_data.append(submission_data)
    except Exception as e:
        print(f"Error assembling submission data: {e}")
        return []
    finally:
        if local_session_created and db_session:
            db_session.close()
    return final_submission_data


__all__ = ["assemble_submission_data"]


