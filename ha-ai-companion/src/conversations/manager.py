"""
Conversation session persistence for HA AI Companion.

Saves each conversation as a JSON file in /config/.ai_agent_sessions/.
Sessions are automatically pruned to MAX_SESSIONS most-recent entries.
"""
import base64
import binascii
import json
import logging
import re
import shutil
import uuid
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_SAFE_ID = re.compile(r'[^a-zA-Z0-9_\-]')
_IMAGE_ID_RE = re.compile(r'^[a-f0-9]{16}\.(jpg|png|webp|gif)$')
_DATA_URL_RE = re.compile(r'^data:(image/(?:png|jpeg|webp|gif));base64,([A-Za-z0-9+/=]+)$')
_MIME_TO_EXT = {
    'image/jpeg': 'jpg',
    'image/png': 'png',
    'image/webp': 'webp',
    'image/gif': 'gif',
}
_EXT_TO_MIME = {ext: mime for mime, ext in _MIME_TO_EXT.items()}
MAX_IMAGES_PER_SESSION = 12


class ConversationManager:
    """Manages persistent conversation sessions stored as JSON files."""

    DEFAULT_MAX_SESSIONS = 50

    def __init__(self, sessions_dir: str, max_sessions: int = DEFAULT_MAX_SESSIONS):
        self.sessions_dir = Path(sessions_dir)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.MAX_SESSIONS = max(1, max_sessions)
        # Tombstones for recently-deleted ids. A background run's persist callback
        # (main.py) reloads-and-saves on completion; if the user deleted the session
        # while its run was still executing, that save would resurrect the deleted
        # file. save_session refuses any id present here. IDs are never reused, so
        # this is safe; bounded so it cannot grow without limit.
        self._tombstones: deque = deque(maxlen=500)
        logger.info("ConversationManager initialised at %s (max_sessions=%d)", self.sessions_dir, self.MAX_SESSIONS)
        # Enforce limit immediately so a config change takes effect on restart
        self._prune_sync()

    def _path(self, session_id: str) -> Path:
        safe = _SAFE_ID.sub('', session_id)[:64] or 'session'
        return self.sessions_dir / f"{safe}.json"

    def _images_dir(self, session_id: str) -> Path:
        return self.sessions_dir / f"{self._path(session_id).stem}_images"

    def _safe_image_path(self, session_id: str, image_id: str) -> Optional[Path]:
        if not isinstance(image_id, str) or not _IMAGE_ID_RE.fullmatch(image_id):
            return None
        img_dir = self._images_dir(session_id).resolve()
        sessions_root = self.sessions_dir.resolve()
        if img_dir.parent != sessions_root:
            return None
        candidate = (img_dir / image_id).resolve()
        if candidate.parent != img_dir:
            return None
        return candidate

    def _delete_images_dir(self, stem: str) -> None:
        img_dir = self.sessions_dir / f"{stem}_images"
        if img_dir.exists():
            shutil.rmtree(img_dir, ignore_errors=True)

    def save_images(self, session_id: str, data_urls: List[str]) -> List[str]:
        """Persist validated image data URLs as binary files for this session."""
        if not session_id or not data_urls:
            return []
        img_dir = self._images_dir(session_id)
        saved_ids: List[str] = []
        for url in data_urls:
            match = _DATA_URL_RE.fullmatch(url) if isinstance(url, str) else None
            if not match:
                logger.warning("Skipping invalid image data URL for session %s", session_id)
                continue
            mime, b64_data = match.group(1), match.group(2)
            ext = _MIME_TO_EXT.get(mime)
            if not ext:
                continue
            try:
                raw = base64.b64decode(b64_data, validate=True)
            except (binascii.Error, ValueError):
                logger.warning("Skipping malformed base64 image for session %s", session_id)
                continue
            img_dir.mkdir(parents=True, exist_ok=True)
            image_id = f"{uuid.uuid4().hex[:16]}.{ext}"
            (img_dir / image_id).write_bytes(raw)
            saved_ids.append(image_id)

        if img_dir.exists():
            existing = sorted(
                (p for p in img_dir.iterdir() if p.is_file()),
                key=lambda p: p.stat().st_mtime,
            )
            excess = len(existing) - MAX_IMAGES_PER_SESSION
            for old in existing[:max(0, excess)]:
                old.unlink(missing_ok=True)
        return saved_ids

    def load_image_bytes(self, session_id: str, image_id: str) -> Optional[Tuple[bytes, str]]:
        """Load raw image bytes and MIME type for a session-scoped image ID."""
        path = self._safe_image_path(session_id, image_id)
        if path is None or not path.is_file():
            return None
        ext = path.suffix.lstrip('.').lower()
        mime = _EXT_TO_MIME.get(ext)
        if not mime:
            return None
        try:
            return path.read_bytes(), mime
        except OSError as e:
            logger.warning("Failed to read image %s/%s: %s", session_id, image_id, e)
            return None

    def load_image_data_url(self, session_id: str, image_id: str) -> Optional[str]:
        """Load a saved session image as a base64 data URL."""
        loaded = self.load_image_bytes(session_id, image_id)
        if loaded is None:
            return None
        raw, mime = loaded
        b64 = base64.b64encode(raw).decode('ascii')
        return f"data:{mime};base64,{b64}"

    @staticmethod
    def _auto_title(messages: List[Dict]) -> str:
        for msg in messages:
            if msg.get('role') == 'user' and msg.get('content'):
                title = str(msg['content'])[:60].strip()
                if title:
                    return title
        return "New conversation"

    async def list_sessions(self) -> List[Dict]:
        """Return sessions sorted by most-recently updated."""
        sessions = []
        try:
            paths = sorted(
                self.sessions_dir.glob("*.json"),
                key=lambda p: p.stat().st_mtime,
                reverse=True
            )
            for path in paths:
                try:
                    data = json.loads(path.read_text(encoding='utf-8'))
                    visible = [m for m in data.get('messages', []) if m.get('role') in ('user', 'assistant')]
                    sessions.append({
                        'id': data.get('id', path.stem),
                        'title': data.get('title', 'Untitled'),
                        'created_at': data.get('created_at', ''),
                        'updated_at': data.get('updated_at', ''),
                        'message_count': len(visible),
                    })
                except Exception:
                    continue
        except Exception as e:
            logger.error("list_sessions error: %s", e)
        return sessions

    async def save_session(self, session_id: str, title: str, messages: List[Dict]) -> bool:
        """Create or overwrite a session file."""
        if session_id in self._tombstones:
            logger.info("Refusing to resurrect deleted session %s", session_id)
            return False
        path = self._path(session_id)
        try:
            now = datetime.now().isoformat()
            existing_created = now
            if path.exists():
                try:
                    existing_created = json.loads(path.read_text(encoding='utf-8')).get('created_at', now)
                except Exception:
                    pass

            data = {
                'id': session_id,
                'title': title,
                'created_at': existing_created,
                'updated_at': now,
                'messages': messages,
            }
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
            await self._prune()
            return True
        except Exception as e:
            logger.error("save_session(%s) error: %s", session_id, e)
            return False

    async def load_session(self, session_id: str) -> Optional[Dict]:
        """Return full session dict or None if not found."""
        path = self._path(session_id)
        try:
            if path.exists():
                return json.loads(path.read_text(encoding='utf-8'))
        except Exception as e:
            logger.error("load_session(%s) error: %s", session_id, e)
        return None

    async def delete_session(self, session_id: str) -> bool:
        """Delete a session file and its attached images. Returns True if deleted."""
        path = self._path(session_id)
        try:
            self._delete_images_dir(path.stem)
            if path.exists():
                path.unlink()
                self._tombstones.append(session_id)
                logger.info("Deleted session %s", session_id)
                return True
        except Exception as e:
            logger.error("delete_session(%s) error: %s", session_id, e)
        return False

    def _prune_sync(self):
        """Synchronous prune — called on init so a config change takes effect on restart."""
        try:
            paths = sorted(
                self.sessions_dir.glob("*.json"),
                key=lambda p: p.stat().st_mtime,
                reverse=True
            )
            for old in paths[self.MAX_SESSIONS:]:
                old.unlink(missing_ok=True)
                self._delete_images_dir(old.stem)
                logger.info("Pruned old session on startup: %s", old.name)
        except Exception:
            pass

    async def _prune(self):
        """Remove oldest sessions beyond MAX_SESSIONS."""
        try:
            paths = sorted(
                self.sessions_dir.glob("*.json"),
                key=lambda p: p.stat().st_mtime,
                reverse=True
            )
            for old in paths[self.MAX_SESSIONS:]:
                old.unlink(missing_ok=True)
                self._delete_images_dir(old.stem)
                logger.debug("Pruned old session: %s", old.name)
        except Exception:
            pass

    async def search_sessions(self, query: str, limit: int = 3) -> List[Dict]:
        """
        Keyword search across stored conversation sessions.

        Tokenises the query, scores each session by total keyword hits across
        user/assistant messages, and returns the top sessions with excerpts.
        """
        keywords = [w.lower() for w in re.split(r'\W+', query) if len(w) >= 3]
        if not keywords:
            return []

        results = []
        paths = sorted(
            self.sessions_dir.glob("*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )

        for path in paths:
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
                session_matches = []
                for msg in data.get('messages', []):
                    if msg.get('role') not in ('user', 'assistant'):
                        continue
                    content = msg.get('content', '')
                    if not isinstance(content, str) or not content.strip():
                        continue
                    content_lower = content.lower()
                    hits = sum(1 for kw in keywords if kw in content_lower)
                    if hits:
                        session_matches.append({
                            'role': msg['role'],
                            'excerpt': content[:300].strip(),
                            'hits': hits,
                        })
                if session_matches:
                    session_matches.sort(key=lambda m: m['hits'], reverse=True)
                    results.append({
                        'session_id': data.get('id', path.stem),
                        'title': data.get('title', 'Untitled'),
                        'updated_at': data.get('updated_at', ''),
                        'total_hits': sum(m['hits'] for m in session_matches),
                        'matches': session_matches[:3],
                    })
            except Exception:
                continue

        results.sort(key=lambda r: r['total_hits'], reverse=True)
        return results[:limit]
