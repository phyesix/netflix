#!/usr/bin/env python3
"""Netflix Top 10 (country) -> Sonarr / Radarr sync.

Reads Netflix's official weekly Top 10 data (Tudum), filters it to one
country (Turkey by default), and adds the TV shows to Sonarr and the films to
Radarr. By default every new title is first asked on Telegram and only added
after approval. Only the Python standard library is used.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import html
import http.client
import io
import json
import logging
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

log = logging.getLogger("top10arr")

DEFAULT_TOP10_URL = "https://www.netflix.com/tudum/top10/data/all-weeks-countries.tsv"
USER_AGENT = "top10arr/1.0 (+https://github.com/phyesix/netflix)"


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
def env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else default


def env_bool(name: str, default: bool) -> bool:
    value = env(name)
    if value is None:
        return default
    return value.lower() in ("1", "true", "yes", "on", "evet")


def env_int(name: str, default: int) -> int:
    value = env(name)
    return int(value) if value is not None else default


def env_list(name: str) -> list[str]:
    value = env(name)
    return [v.strip() for v in value.split(",") if v.strip()] if value else []


@dataclass
class ArrConfig:
    url: str
    api_key: str
    quality_profile: str | None
    root_folder: str | None
    tags: list[str]
    search: bool
    monitor: str | None = None               # Sonarr only
    language_profile: str | None = None      # Sonarr v3 only
    minimum_availability: str | None = None  # Radarr only


@dataclass
class Config:
    country: str
    top10_url: str
    weeks: int
    max_rank: int
    exclude: list[str]
    state_file: str
    dry_run: bool
    interval_hours: float
    cron_schedule: str | None
    timezone: str
    run_on_start: bool
    sonarr: ArrConfig | None
    radarr: ArrConfig | None
    require_approval: bool = True
    telegram_token: str | None = None
    telegram_chat_id: str | None = None
    telegram_api_url: str = "https://api.telegram.org"

    @classmethod
    def from_env(cls) -> "Config":
        sonarr = radarr = None
        if env("SONARR_URL") and env("SONARR_API_KEY"):
            sonarr = ArrConfig(
                url=env("SONARR_URL").rstrip("/"),
                api_key=env("SONARR_API_KEY"),
                quality_profile=env("SONARR_QUALITY_PROFILE"),
                root_folder=env("SONARR_ROOT_FOLDER"),
                tags=env_list("SONARR_TAGS"),
                search=env_bool("SONARR_SEARCH", True),
                monitor=env("SONARR_MONITOR", "all"),
                language_profile=env("SONARR_LANGUAGE_PROFILE"),
            )
        if env("RADARR_URL") and env("RADARR_API_KEY"):
            radarr = ArrConfig(
                url=env("RADARR_URL").rstrip("/"),
                api_key=env("RADARR_API_KEY"),
                quality_profile=env("RADARR_QUALITY_PROFILE"),
                root_folder=env("RADARR_ROOT_FOLDER"),
                tags=env_list("RADARR_TAGS"),
                search=env_bool("RADARR_SEARCH", True),
                minimum_availability=env("RADARR_MINIMUM_AVAILABILITY", "released"),
            )
        return cls(
            country=env("NETFLIX_COUNTRY", "TR").upper(),
            top10_url=env("TOP10_URL", DEFAULT_TOP10_URL),
            weeks=env_int("TOP10_WEEKS", 1),
            max_rank=env_int("TOP10_MAX_RANK", 10),
            exclude=[normalize(t) for t in env_list("EXCLUDE_TITLES")],
            state_file=env("STATE_FILE", "state.json"),
            dry_run=env_bool("DRY_RUN", False),
            interval_hours=float(env("INTERVAL_HOURS", "0")),
            cron_schedule=env("CRON_SCHEDULE"),
            timezone=env("TZ", "Europe/Istanbul"),
            run_on_start=env_bool("RUN_ON_START", True),
            sonarr=sonarr,
            radarr=radarr,
            require_approval=env_bool("REQUIRE_APPROVAL", True),
            telegram_token=env("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=env("TELEGRAM_CHAT_ID"),
        )


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def normalize(title: str) -> str:
    """Lowercase, strip accents and punctuation for fuzzy title comparison."""
    title = unicodedata.normalize("NFKD", title.replace("ı", "i"))
    title = "".join(c for c in title if not unicodedata.combining(c)).lower()
    title = title.replace("&", "and")
    title = re.sub(r"[^a-z0-9]+", " ", title)
    return re.sub(r"^(the|a|an) ", "", title.strip())


def http_request(url: str, method: str = "GET", headers: dict | None = None,
                 body: dict | None = None, timeout: int = 60) -> bytes:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent", USER_AGENT)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


# --------------------------------------------------------------------------- #
# Netflix Top 10
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Top10Entry:
    week: str
    kind: str   # "tv" or "movie"
    rank: int
    title: str
    season_title: str


def parse_top10(tsv_text: str, country: str, weeks: int, max_rank: int) -> list[Top10Entry]:
    """Return the entries of the latest `weeks` weeks for `country`."""
    rows = [r for r in csv.DictReader(io.StringIO(tsv_text), delimiter="\t")
            if (r.get("country_iso2") or "").upper() == country]
    if not rows:
        return []
    latest_weeks = sorted({r["week"] for r in rows}, reverse=True)[:max(weeks, 1)]
    entries: dict[tuple[str, str], Top10Entry] = {}
    for r in rows:
        if r["week"] not in latest_weeks:
            continue
        rank = int(r["weekly_rank"])
        if rank > max_rank:
            continue
        kind = "tv" if r["category"].strip().lower().startswith("tv") else "movie"
        title = r["show_title"].strip()
        season = (r.get("season_title") or "").strip()
        if season.upper() == "N/A":
            season = ""
        entry = Top10Entry(r["week"], kind, rank, title, season)
        # Same show may appear in several weeks / seasons: keep one per title.
        key = (kind, normalize(title))
        if key not in entries or entry.week > entries[key].week:
            entries[key] = entry
    return sorted(entries.values(), key=lambda e: (e.kind, e.rank))


def download(url: str, attempts: int = 5, timeout: int = 120) -> bytes:
    """Download a large file robustly.

    Asks for gzip to shrink the ~30 MB TSV, and when the connection drops
    mid-transfer resumes with an HTTP Range request instead of starting over.
    """
    buf = bytearray()
    encoding = None
    expected = None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url)
        req.add_header("User-Agent", USER_AGENT)
        req.add_header("Accept-Encoding", "gzip")
        if buf:
            req.add_header("Range", f"bytes={len(buf)}-")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", None) or 200
                resp_encoding = (resp.headers.get("Content-Encoding") or "").lower() or None
                if status != 206 or resp_encoding != encoding:
                    # Fresh (full) response: server ignored Range or changed encoding.
                    buf.clear()
                    encoding = resp_encoding
                    length = resp.headers.get("Content-Length")
                    expected = int(length) if length and length.isdigit() else None
                while True:
                    try:
                        chunk = resp.read(1 << 16)
                    except http.client.IncompleteRead as e:
                        buf += e.partial
                        raise
                    if not chunk:
                        break
                    buf += chunk
            if expected is not None and len(buf) < expected:
                raise http.client.IncompleteRead(b"", expected - len(buf))
            data = bytes(buf)
            return gzip.decompress(data) if encoding == "gzip" else data
        except (http.client.HTTPException, urllib.error.URLError, OSError) as e:
            if isinstance(e, urllib.error.HTTPError) and e.code == 416:
                buf.clear()  # our partial data no longer matches: restart
            if attempt == attempts:
                raise
            wait = min(2 ** attempt, 30)
            log.warning("İndirme kesildi (%s, %d bayt alındı); %d sn sonra %s (deneme %d/%d)",
                        type(e).__name__, len(buf), wait,
                        "kaldığı yerden devam edilecek" if buf else "tekrar denenecek",
                        attempt + 1, attempts)
            time.sleep(wait)
    raise RuntimeError("unreachable")


def fetch_top10(cfg: Config) -> list[Top10Entry]:
    log.info("Netflix Top 10 verisi indiriliyor: %s", cfg.top10_url)
    text = download(cfg.top10_url).decode("utf-8-sig")
    entries = parse_top10(text, cfg.country, cfg.weeks, cfg.max_rank)
    if entries:
        log.info("%s için %d içerik bulundu (hafta: %s)", cfg.country, len(entries),
                 ", ".join(sorted({e.week for e in entries})))
    else:
        log.warning("%s için Top 10 verisi bulunamadı", cfg.country)
    return entries


# --------------------------------------------------------------------------- #
# Sonarr / Radarr
# --------------------------------------------------------------------------- #
class ArrClient:
    def __init__(self, name: str, cfg: ArrConfig):
        self.name = name
        self.cfg = cfg

    def api(self, path: str, method: str = "GET", body: dict | None = None, **params):
        url = f"{self.cfg.url}/api/v3/{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        raw = http_request(url, method, {"X-Api-Key": self.cfg.api_key}, body)
        return json.loads(raw) if raw else None

    def lookup(self, title: str) -> dict | None:
        return best_match(title, self.api(self.lookup_path, term=title))

    def lookup_id(self, external_id: int) -> dict | None:
        results = self.api(self.lookup_path, term=f"{self.id_prefix}:{external_id}")
        return next((r for r in results or [] if r.get(self.id_field) == external_id), None)

    def resolve_quality_profile(self) -> int:
        profiles = self.api("qualityprofile")
        return self._pick(profiles, self.cfg.quality_profile, "quality profile")

    def resolve_root_folder(self) -> str:
        folders = self.api("rootfolder")
        if not folders:
            raise RuntimeError(f"{self.name}: hiç root folder tanımlı değil")
        if self.cfg.root_folder:
            for f in folders:
                if f["path"].rstrip("/") == self.cfg.root_folder.rstrip("/"):
                    return f["path"]
            raise RuntimeError(f"{self.name}: root folder bulunamadı: {self.cfg.root_folder}")
        return folders[0]["path"]

    def resolve_tags(self) -> list[int]:
        if not self.cfg.tags:
            return []
        existing = {t["label"].lower(): t["id"] for t in self.api("tag")}
        ids = []
        for label in self.cfg.tags:
            if label.lower() not in existing:
                created = self.api("tag", "POST", {"label": label})
                existing[label.lower()] = created["id"]
            ids.append(existing[label.lower()])
        return ids

    def _pick(self, items: list[dict], wanted: str | None, what: str) -> int:
        if not items:
            raise RuntimeError(f"{self.name}: hiç {what} tanımlı değil")
        if not wanted:
            return items[0]["id"]
        for item in items:
            if str(item["id"]) == wanted or item["name"].lower() == wanted.lower():
                return item["id"]
        raise RuntimeError(f"{self.name}: {what} bulunamadı: {wanted}")


def best_match(title: str, results: list[dict]) -> dict | None:
    """Pick the lookup result that best matches the Netflix title."""
    if not results:
        return None
    wanted = normalize(title)

    def names(r: dict) -> list[str]:
        alts = [a.get("title", "") for a in r.get("alternateTitles") or []]
        return [normalize(n) for n in [r.get("title", ""), r.get("originalTitle", ""), *alts] if n]

    exact = [r for r in results if wanted in names(r)]
    if exact:
        # Several exact matches (remakes etc.): Top 10 content is usually the newest.
        return max(exact, key=lambda r: r.get("year") or 0)
    return results[0]


class Sonarr(ArrClient):
    lookup_path = "series/lookup"
    id_field, id_prefix = "tvdbId", "tvdb"

    def add(self, entry: Top10Entry, dry_run: bool, match: dict | None = None) -> str:
        match = match or self.lookup(entry.title)
        if not match:
            return "not_found"
        label = f"{match['title']} ({match.get('year')}) [tvdb:{match.get('tvdbId')}]"
        if match.get("id"):
            log.info("  Sonarr: zaten var -> %s", label)
            return "exists"
        if dry_run:
            log.info("  Sonarr: [DRY RUN] eklenecek -> %s", label)
            return "dry_run"
        body = dict(match)
        body.update({
            "qualityProfileId": self.quality_profile_id,
            "rootFolderPath": self.root_folder,
            "monitored": True,
            "seasonFolder": True,
            "tags": self.tag_ids,
            "addOptions": {
                "monitor": self.cfg.monitor,
                "searchForMissingEpisodes": self.cfg.search,
                "searchForCutoffUnmetEpisodes": False,
            },
        })
        if self.language_profile_id is not None:
            body["languageProfileId"] = self.language_profile_id
        self.api("series", "POST", body)
        log.info("  Sonarr: eklendi -> %s", label)
        return "added"

    def prepare(self) -> None:
        self.quality_profile_id = self.resolve_quality_profile()
        self.root_folder = self.resolve_root_folder()
        self.tag_ids = self.resolve_tags()
        self.language_profile_id = None
        # Sonarr v3 requires a language profile; v4 removed the endpoint.
        try:
            profiles = self.api("languageprofile")
        except urllib.error.HTTPError:
            profiles = None
        if profiles:
            self.language_profile_id = self._pick(profiles, self.cfg.language_profile,
                                                  "language profile")


class Radarr(ArrClient):
    lookup_path = "movie/lookup"
    id_field, id_prefix = "tmdbId", "tmdb"

    def add(self, entry: Top10Entry, dry_run: bool, match: dict | None = None) -> str:
        match = match or self.lookup(entry.title)
        if not match:
            return "not_found"
        label = f"{match['title']} ({match.get('year')}) [tmdb:{match.get('tmdbId')}]"
        if match.get("id"):
            log.info("  Radarr: zaten var -> %s", label)
            return "exists"
        if dry_run:
            log.info("  Radarr: [DRY RUN] eklenecek -> %s", label)
            return "dry_run"
        body = dict(match)
        body.update({
            "qualityProfileId": self.quality_profile_id,
            "rootFolderPath": self.root_folder,
            "monitored": True,
            "minimumAvailability": self.cfg.minimum_availability,
            "tags": self.tag_ids,
            "addOptions": {"searchForMovie": self.cfg.search},
        })
        self.api("movie", "POST", body)
        log.info("  Radarr: eklendi -> %s", label)
        return "added"

    def prepare(self) -> None:
        self.quality_profile_id = self.resolve_quality_profile()
        self.root_folder = self.resolve_root_folder()
        self.tag_ids = self.resolve_tags()


# --------------------------------------------------------------------------- #
# State (so already handled titles are not looked up again every run)
# --------------------------------------------------------------------------- #
def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as e:
        log.warning("State dosyası okunamadı (%s), sıfırdan başlanıyor", e)
        return {}


def save_state(path: str, state: dict) -> None:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# Telegram approval
# --------------------------------------------------------------------------- #
YES_WORDS = {"ok", "okey", "okay", "evet", "tamam", "indir", "e", "👍"}
NO_WORDS = {"hayir", "no", "yok", "indirme", "gec", "h", "👎"}
OFFSET_KEY = "_telegram_offset"
POLL_SECONDS = 50


class Telegram:
    def __init__(self, cfg: Config):
        self.base = f"{cfg.telegram_api_url}/bot{cfg.telegram_token}"
        self.chat_id = cfg.telegram_chat_id

    def call(self, method: str, http_timeout: int = 60, **params):
        for attempt in (1, 2):
            try:
                raw = http_request(f"{self.base}/{method}", "POST", body=params,
                                   timeout=http_timeout)
                return json.loads(raw)["result"]
            except urllib.error.HTTPError as e:
                if e.code != 429 or attempt == 2:
                    raise
                time.sleep(json.loads(e.read()).get("parameters", {}).get("retry_after", 5))

    def updates(self, offset: int, wait: int) -> list[dict]:
        return self.call("getUpdates", http_timeout=wait + 15, offset=offset, timeout=wait,
                         allowed_updates=["message", "callback_query"])

    def send(self, text: str, chat_id: str | None = None, **params):
        return self.call("sendMessage", chat_id=chat_id or self.chat_id, text=text,
                         parse_mode="HTML", **params)


def make_clients(cfg: Config) -> dict[str, ArrClient]:
    clients: dict[str, ArrClient] = {}
    if cfg.sonarr:
        clients["tv"] = Sonarr("Sonarr", cfg.sonarr)
    if cfg.radarr:
        clients["movie"] = Radarr("Radarr", cfg.radarr)
    return clients


def question_text(entry: Top10Entry, match: dict, country: str) -> str:
    kind = "Dizi" if entry.kind == "tv" else "Film"
    lines = [f"🍿 <b>{html.escape(match['title'])}</b> ({match.get('year') or '?'})",
             f"{kind} · Netflix {country} Top 10'da #{entry.rank}"]
    if entry.season_title:
        lines.append(html.escape(entry.season_title))
    overview = (match.get("overview") or "").strip()
    if overview:
        if len(overview) > 400:
            overview = overview[:400].rstrip() + "…"
        lines += ["", html.escape(overview)]
    lines += ["", "Bu popüler, indireyim mi?"]
    return "\n".join(lines)


def ask(telegram: Telegram, key: str, entry: Top10Entry, client: ArrClient,
        match: dict, country: str) -> dict:
    """Send the question and return the pending state record."""
    token = hashlib.sha1(key.encode()).hexdigest()[:16]
    buttons = [[{"text": "✅ OK, indir", "callback_data": f"y:{token}"},
                {"text": "❌ Hayır", "callback_data": f"n:{token}"}]]
    params = {"reply_markup": {"inline_keyboard": buttons}}
    poster = match.get("remotePoster")
    if poster:
        params["link_preview_options"] = {"url": poster, "show_above_text": True}
    message = telegram.send(question_text(entry, match, country), **params)
    return {"status": "pending", "title": entry.title, "week": entry.week,
            "kind": entry.kind, "rank": entry.rank, "token": token,
            "external_id": match.get(client.id_field), "message_id": message["message_id"],
            "updated": now_iso()}


def add_approved(cfg: Config, record: dict, client: ArrClient | None = None) -> str:
    """Add an approved title; on failure it stays `approved` and is retried."""
    record["status"] = "approved"
    record["updated"] = now_iso()
    try:
        if client is None:
            client = make_clients(cfg).get(record["kind"])
            if client is None:
                return "error"
            client.prepare()
        external_id = record.get("external_id")
        match = client.lookup_id(external_id) if external_id else client.lookup(record["title"])
        if not match:
            log.warning("  %s: onaylanan içerik bulunamadı: %s", client.name, record["title"])
            return "error"
        entry = Top10Entry(record["week"], record["kind"], record["rank"], record["title"], "")
        status = client.add(entry, False, match)
    except urllib.error.HTTPError as e:
        log.error("  Ekleme hatası (%s): %s", e.code, e.read().decode(errors="replace")[:300])
        return "error"
    except (urllib.error.URLError, TimeoutError, RuntimeError) as e:
        log.error("  Ekleme hatası: %s", e)
        return "error"
    record["status"] = status
    return status


RESULT_TEXT = {
    "added": "✅ Eklendi, indirilecek",
    "exists": "ℹ️ Zaten kütüphanede",
    "rejected": "❌ İndirilmeyecek",
    "error": "⚠️ Onaylandı ama şu an eklenemedi, sonra tekrar denenecek",
}


def decide(cfg: Config, telegram: Telegram, record: dict, approved: bool) -> str:
    if approved:
        result = add_approved(cfg, record)
    else:
        record.update(status="rejected", updated=now_iso())
        result = "rejected"
    text = f"{RESULT_TEXT[result]}: <b>{html.escape(record['title'])}</b>"
    try:
        telegram.call("editMessageReplyMarkup", chat_id=telegram.chat_id,
                      message_id=record["message_id"])
        telegram.send(text, reply_parameters={"message_id": record["message_id"],
                                              "allow_sending_without_reply": True})
    except urllib.error.URLError as e:
        log.warning("Telegram'a sonuç yazılamadı: %s", e)
    return result


def handle_update(cfg: Config, telegram: Telegram, state: dict, update: dict) -> None:
    callback = update.get("callback_query")
    message = (callback or {}).get("message") or update.get("message") or {}
    chat_id = str((message.get("chat") or {}).get("id", ""))
    if not chat_id:
        return
    if not telegram.chat_id:
        log.info("Telegram mesajı geldi, TELEGRAM_CHAT_ID=%s", chat_id)
        telegram.send(f"TELEGRAM_CHAT_ID={chat_id}", chat_id=chat_id)
        return
    if chat_id != telegram.chat_id:
        log.warning("Yetkisiz sohbetten gelen mesaj yok sayıldı (chat id: %s)", chat_id)
        return

    records = [r for k, r in state.items() if k != OFFSET_KEY]
    pending = [r for r in records if r.get("status") == "pending"]
    if callback:
        action, _, token = (callback.get("data") or "").partition(":")
        record = next((r for r in pending if r.get("token") == token), None)
        try:  # stops the button spinner; fails for clicks older than a few minutes
            telegram.call("answerCallbackQuery", callback_query_id=callback["id"],
                          text="" if record else "Bu soru zaten yanıtlanmış")
        except urllib.error.URLError:
            pass
        if record and action in ("y", "n"):
            decide(cfg, telegram, record, action == "y")
        return

    text = (message.get("text") or "").strip()
    word = text if text in ("👍", "👎") else normalize(text)
    if word not in YES_WORDS | NO_WORDS:
        return
    replied = (message.get("reply_to_message") or {}).get("message_id")
    if replied:
        record = next((r for r in pending if r.get("message_id") == replied), None)
    else:
        record = pending[0] if len(pending) == 1 else None
    if record:
        decide(cfg, telegram, record, word in YES_WORDS)
    elif pending:
        telegram.send(f"{len(pending)} soru bekliyor. Hangisi olduğunu anlayabilmem için "
                      "butona bas ya da o mesajı yanıtla.")


def poll_telegram(cfg: Config, timeout: int) -> None:
    """Long poll once and apply whatever the user answered."""
    telegram = Telegram(cfg)
    state = load_state(cfg.state_file)
    updates = telegram.updates(state.get(OFFSET_KEY, 0), timeout)
    for update in updates:
        state[OFFSET_KEY] = update["update_id"] + 1
        try:
            handle_update(cfg, telegram, state, update)
        except Exception:  # one bad update must not block the queue
            log.exception("Telegram mesajı işlenemedi")
        save_state(cfg.state_file, state)


def listening(cfg: Config) -> bool:
    return bool(cfg.require_approval and cfg.telegram_token and not cfg.dry_run)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run_once(cfg: Config) -> dict[str, int]:
    entries = fetch_top10(cfg)
    clients = make_clients(cfg)
    for client in clients.values():
        client.prepare()

    state = load_state(cfg.state_file)
    stats: dict[str, int] = {}
    telegram = None
    if cfg.require_approval and cfg.telegram_token and cfg.telegram_chat_id:
        telegram = Telegram(cfg)
    elif cfg.require_approval:
        log.warning("Onay açık ama TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID eksik: hiçbir şey eklenmeyecek")

    # Approved titles whose add failed earlier (may have left the list since).
    if not cfg.dry_run:
        for key, record in state.items():
            if key == OFFSET_KEY or record.get("status") != "approved":
                continue
            client = clients.get(record["kind"])
            if client:
                status = add_approved(cfg, record, client)
                stats[status] = stats.get(status, 0) + 1

    for entry in entries:
        key = f"{entry.kind}:{normalize(entry.title)}"
        tag = "Dizi" if entry.kind == "tv" else "Film"
        log.info("#%d %s: %s%s", entry.rank, tag, entry.title,
                 f" ({entry.season_title})" if entry.season_title else "")
        client = clients.get(entry.kind)
        if client is None:
            status = "skipped_no_client"
        elif normalize(entry.title) in cfg.exclude:
            status = "excluded"
        elif state.get(key, {}).get("status") in ("added", "exists", "rejected"):
            status = "already_handled"
        elif state.get(key, {}).get("status") in ("pending", "approved"):
            status = "waiting"
        else:
            try:
                if not cfg.require_approval:
                    status = client.add(entry, cfg.dry_run)
                else:
                    match = client.lookup(entry.title)
                    if not match:
                        status = "not_found"
                    elif match.get("id"):
                        status = "exists"
                    elif cfg.dry_run:
                        log.info("  [DRY RUN] sorulacak -> %s (%s)", match["title"], match.get("year"))
                        status = "dry_run"
                    elif telegram is None:
                        status = "not_asked"
                    else:
                        state[key] = ask(telegram, key, entry, client, match, cfg.country)
                        save_state(cfg.state_file, state)  # never ask twice
                        log.info("  Telegram'dan soruldu -> %s", match["title"])
                        status = "asked"
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="replace")[:300]
                log.error("  %s hatası (%s): %s", client.name, e.code, detail)
                status = "error"
            except (urllib.error.URLError, TimeoutError, RuntimeError) as e:
                log.error("  %s hatası: %s", client.name, e)
                status = "error"
            if status == "not_found":
                log.warning("  %s: eşleşme bulunamadı", client.name)
            if status in ("added", "exists", "not_found") and not cfg.dry_run:
                state[key] = {"status": status, "title": entry.title, "week": entry.week,
                              "updated": now_iso()}
        stats[status] = stats.get(status, 0) + 1

    if not cfg.dry_run:
        save_state(cfg.state_file, state)
    log.info("Özet: %s", ", ".join(f"{k}={v}" for k, v in sorted(stats.items())) or "boş")
    return stats


# --------------------------------------------------------------------------- #
# Built-in cron scheduler
# --------------------------------------------------------------------------- #
class CronSchedule:
    """Minimal 5-field cron expression (minute hour day month weekday).

    Supports `*`, numbers, ranges (`1-5`), lists (`1,3`) and steps (`*/6`,
    `0-30/10`). Weekday 0 and 7 are Sunday. As in classic cron, when both day
    and weekday are restricted a match on either one is enough.
    """

    RANGES = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]

    def __init__(self, expr: str):
        fields = expr.split()
        if len(fields) != 5:
            raise ValueError(f"Geçersiz cron ifadesi (5 alan olmalı): {expr!r}")
        self.expr = expr
        parsed = [self._parse(f, lo, hi) for f, (lo, hi) in zip(fields, self.RANGES)]
        self.minutes, self.hours, self.days, self.months, weekdays = parsed
        self.weekdays = {d % 7 for d in weekdays}
        self.day_any = fields[2] == "*"
        self.weekday_any = fields[4] == "*"

    @staticmethod
    def _parse(field: str, lo: int, hi: int) -> set[int]:
        values: set[int] = set()
        for part in field.split(","):
            rng, _, step = part.partition("/")
            if rng == "*":
                start, end = lo, hi
            elif "-" in rng:
                start, end = (int(x) for x in rng.split("-", 1))
            else:
                start = int(rng)
                end = hi if step else start
            step_n = int(step) if step else 1
            if not (lo <= start <= end <= hi) or step_n < 1:
                raise ValueError(f"Geçersiz cron alanı: {field!r}")
            values.update(range(start, end + 1, step_n))
        return values

    def _day_matches(self, dt: datetime) -> bool:
        day_ok = dt.day in self.days
        weekday_ok = (dt.isoweekday() % 7) in self.weekdays
        if self.day_any or self.weekday_any:
            return day_ok and weekday_ok
        return day_ok or weekday_ok

    def next_after(self, dt: datetime) -> datetime:
        """First matching minute strictly after `dt` (keeps dt's tzinfo)."""
        t = dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = t + timedelta(days=366 * 5)
        while t < limit:
            if t.month not in self.months or not self._day_matches(t):
                t = (t + timedelta(days=1)).replace(hour=0, minute=0)
            elif t.hour not in self.hours:
                t = (t + timedelta(hours=1)).replace(minute=0)
            elif t.minute not in self.minutes:
                t += timedelta(minutes=1)
            else:
                return t
        raise ValueError(f"Cron ifadesi hiç eşleşmiyor: {self.expr!r}")


def sleep_until(target: datetime) -> None:
    while True:
        remaining = (target - datetime.now(target.tzinfo)).total_seconds()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 300))


def wait_until(cfg: Config, target: datetime) -> None:
    """Sleep until `target`, answering Telegram in the meantime."""
    if not listening(cfg):
        sleep_until(target)
        return
    while True:
        remaining = (target - datetime.now(target.tzinfo)).total_seconds()
        if remaining <= 0:
            return
        if not safe_poll(cfg, max(1, min(int(remaining), POLL_SECONDS))):
            time.sleep(min(remaining, 30))


def safe_poll(cfg: Config, timeout: int) -> bool:
    try:
        poll_telegram(cfg, timeout)
        return True
    except Exception as e:  # network blips must not kill the daemon
        log.warning("Telegram'a ulaşılamadı: %s", e)
        return False


def safe_run(cfg: Config) -> bool:
    try:
        run_once(cfg)
        return True
    except Exception:  # keep the daemon alive, retry on the next schedule
        log.exception("Çalıştırma başarısız")
        return False


def main() -> int:
    logging.basicConfig(level=env("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config.from_env()
    log.info("top10arr %s başlıyor (ülke: %s)", env("APP_VERSION", "dev"), cfg.country)
    if not cfg.sonarr and not cfg.radarr:
        log.warning("SONARR_URL/SONARR_API_KEY veya RADARR_URL/RADARR_API_KEY tanımlı değil; "
                    "sadece liste gösterilecek")

    if cfg.cron_schedule:
        tz = ZoneInfo(cfg.timezone)
        schedule = CronSchedule(cfg.cron_schedule)
        log.info("Cron modu: '%s' (%s)", schedule.expr, cfg.timezone)
        if cfg.run_on_start:
            safe_run(cfg)
        while True:
            next_run = schedule.next_after(datetime.now(tz))
            log.info("Sonraki çalışma: %s", next_run.strftime("%Y-%m-%d %H:%M %Z"))
            wait_until(cfg, next_run)
            safe_run(cfg)

    if cfg.interval_hours > 0:
        while True:
            safe_run(cfg)
            log.info("%.1f saat sonra tekrar çalışacak", cfg.interval_hours)
            wait_until(cfg, datetime.now(timezone.utc) + timedelta(hours=cfg.interval_hours))

    if listening(cfg):
        safe_poll(cfg, 0)  # one-shot: pick up answers given since the last run
    return 0 if safe_run(cfg) else 1


if __name__ == "__main__":
    sys.exit(main())
