"""Small read-only workbench views; background APIs retain full journal payloads.

Each request uses its own read transaction. This avoids both the state-changing
Store constructor and sharing the writer connection with a worker thread.
"""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3


LIVE_STATUSES = ("live", "recording", "connecting", "running", "reconnecting", "waiting")
SESSION_FIELDS = ("id", "created_at", "title", "streamer", "streamer_uid", "status", "mode",
                  "duration", "platform", "source_url", "auto_render", "auto_publish", "minimum_score",
                  "style", "warning", "analysis_status", "analysis_warning", "publish_profile",
                  "source_retention", "model_profile", "capture_lane", "analysis_progress", "analyzed_until",
                  "recording_bytes", "danmaku_status")
ANCHOR_FIELDS = ("id", "session_id", "created_at", "origin", "status", "title", "title_variants",
                 "start", "end", "peak", "timestamp", "score", "style", "cover_text", "reason",
                 "summary", "review_reason", "focus_event_ids", "focus_region", "editorial_locked")
JOB_FIELDS = ("id", "session_id", "anchor_id", "created_at", "title", "status", "progress", "error",
              "warning", "render_stage", "duration", "video_url", "cover_url", "package_url",
              "subtitles_url", "publish_error")
PUBLICATION_FIELDS = ("id", "job_id", "session_id", "created_at", "title", "status", "progress",
                      "error", "bvid", "aid", "url", "platform_message", "platform_state",
                      "checked_at", "submitted_at")
EVENT_KINDS = ("transcript", "danmaku", "observation")


def pick(value, fields):
    return {key: value[key] for key in fields if key in value}


def pagination(total, limit, offset):
    return {"total": total, "limit": limit, "offset": offset, "has_more": offset + limit < total}


class WorkbenchQueries:
    def __init__(self, directory):
        self.path = Path(directory) / "clipper.sqlite"

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            yield db
        finally:
            db.close()

    def overview(self, limit=20, offset=0, q="", live_only=False):
        with self.connection() as db:
            conditions, values = [], []
            live_sql = "json_extract(payload,'$.status') IN (" + ",".join("?" for _ in LIVE_STATUSES) + ")"
            if live_only:
                conditions.append(live_sql)
                values.extend(LIVE_STATUSES)
            if q:
                query = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                conditions.append("(COALESCE(json_extract(payload,'$.title'),'') LIKE ? ESCAPE '\\' OR "
                                  "COALESCE(json_extract(payload,'$.streamer'),'') LIKE ? ESCAPE '\\')")
                values.extend((query, query))
            where = " WHERE " + " AND ".join(conditions) if conditions else ""
            total = db.execute("SELECT COUNT(*) FROM sessions" + where, values).fetchone()[0]
            rows = db.execute("SELECT payload FROM sessions" + where + " ORDER BY created DESC,id DESC LIMIT ? OFFSET ?",
                              (*values, limit, offset))
            sessions = [pick(json.loads(row[0]), SESSION_FIELDS) for row in rows]
            counts = {name: db.execute("SELECT COUNT(*) FROM " + name).fetchone()[0]
                      for name in ("sessions", "anchors", "jobs")}
            counts["live"] = db.execute("SELECT COUNT(*) FROM sessions WHERE " + live_sql, LIVE_STATUSES).fetchone()[0]
            return {"sessions": sessions, "pagination": pagination(total, limit, offset), "counts": counts}

    def detail(self, sid, include_playback=True):
        with self.connection() as db:
            row = db.execute("SELECT payload FROM sessions WHERE id=?", (sid,)).fetchone()
            if row is None:
                return None
            source = json.loads(row[0])
            anchors = [pick(json.loads(row[0]), ANCHOR_FIELDS) for row in db.execute(
                "SELECT payload FROM anchors WHERE session_id=? ORDER BY created DESC,id DESC", (sid,))]
            jobs = []
            for row in db.execute("SELECT payload FROM jobs WHERE session_id=? ORDER BY created DESC,id DESC", (sid,)):
                original = json.loads(row[0]); job = pick(original, JOB_FIELDS)
                # Preserve the actual title when a job refers to an old/deleted anchor.
                if not job.get("title"):
                    job["title"] = (original.get("anchor") or {}).get("title", "")
                if isinstance(original.get("live_publication_review"), dict):
                    job["live_publication_review"] = pick(original["live_publication_review"],
                        ("status", "reason", "outcome", "checked_at", "publication_status"))
                jobs.append(job)
            publications = []
            for row in db.execute("SELECT p.payload FROM publications p JOIN jobs j ON p.job_id=j.id "
                                  "WHERE j.session_id=? ORDER BY p.created DESC,p.id DESC", (sid,)):
                original = json.loads(row[0]); publication = pick(original, PUBLICATION_FIELDS)
                if isinstance(original.get("series"), dict):
                    publication["series"] = pick(original["series"], ("status", "name", "url", "error"))
                publications.append(publication)
            # Histogram only needs chat counts, never frame pixels, model traces or
            # transcript snapshots. The quality detector retains its full heatmap.
            duration = max(0, float(source.get("duration") or 0))
            width = max(10, duration / 72)
            heat = [{"time": round(min(duration, (row[0] + .5) * width), 3),
                     "count": row[1], "score": 0}
                    for row in db.execute("SELECT CAST(start / ? AS INTEGER) AS bucket, COUNT(*) "
                                          "FROM events WHERE session_id=? AND kind='danmaku' AND start>=0 AND start<? "
                                          "GROUP BY bucket ORDER BY bucket", (width, sid, duration))]
            present = db.execute("SELECT 1 FROM segments WHERE session_id=? AND "
                                 "COALESCE(json_extract(metadata,'$.retention_removed'),0)=0 LIMIT 1", (sid,)).fetchone()
            media = f"/api/sessions/{sid}/media" if source.get("media_path") else None
            if source.get("mode") == "live" and present:
                media = f"/api/sessions/{sid}/hls/index.m3u8"
            result = {"session": pick(source, SESSION_FIELDS), "anchors": anchors, "jobs": jobs,
                      "publications": publications, "events": [], "media_url": media,
                      "frame_url": f"/api/sessions/{sid}/frame" if source.get("latest_frame") else None,
                      "heatmap": heat, "heatmap_basis": "danmaku_count", "playback_included": include_playback}
            if include_playback:
                segments = [dict(row) for row in db.execute(
                    "SELECT start,end FROM segments WHERE session_id=? AND "
                    "COALESCE(json_extract(metadata,'$.retention_removed'),0)=0 ORDER BY start,id", (sid,))]
                playback, clock = [], 0.0
                if source.get("mode") == "live":
                    for segment in segments:
                        length = segment["end"] - segment["start"]
                        playback.append({"media_start": clock, "media_end": clock + length, **segment})
                        clock += length
                result.update(segments=segments, playback_segments=playback)
            return result

    def events(self, sid, start, end, limit=80, offset=0, selected_ids=()):
        with self.connection() as db:
            if db.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone() is None:
                return None
            where = "session_id=? AND end>=? AND start<=? AND kind IN ('transcript','danmaku','observation')"
            values = (sid, start, end)
            total = db.execute("SELECT COUNT(*) FROM events WHERE " + where, values).fetchone()[0]
            # data may contain the entire ASR response; the editor only needs
            # stable event IDs, times, text and speaker attribution hints.
            columns = "id,kind,start,end,text,json_extract(data,'$.role') AS role,json_extract(data,'$.speaker_uncertain') AS speaker_uncertain"
            def event(row):
                value = dict(row)
                value["data"] = {key: value.pop(key) for key in ("role", "speaker_uncertain") if value[key] is not None}
                value.pop("role", None); value.pop("speaker_uncertain", None)
                return value
            events = [event(row) for row in db.execute("SELECT " + columns + " FROM events WHERE " + where +
                        " ORDER BY start,id LIMIT ? OFFSET ?", (*values, limit, offset))]
            selected = []
            if selected_ids:
                marks = ",".join("?" for _ in selected_ids)
                selected = [event(row) for row in db.execute("SELECT " + columns + " FROM events WHERE session_id=? "
                            "AND kind='danmaku' AND id IN (" + marks + ") ORDER BY start,id", (sid, *selected_ids))]
            return {"events": events, "selected_events": selected,
                    "pagination": pagination(total, limit, offset), "start": start, "end": end}
