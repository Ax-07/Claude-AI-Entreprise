"""Réglages du Studio vidéo modifiables depuis le tableau de bord (et la ligne de commande).

Les choix du propriétaire (voix, chaîne active, cadence) sont écrits dans config.json > video.channels.<id> : ils
l'emportent sur catalogue/chaines/ et un `git pull` ne les écrase jamais. Ils sont aussi appliqués tout de suite au
moteur en cours (pas de redémarrage). Aucune clé API n'est jamais renvoyée au navigateur : seulement « présente / absente ».
"""
from __future__ import annotations

import json
import os
import re

OPENAI_VOICES = ["marin", "cedar", "coral", "sage", "ash", "ballad", "verse", "alloy", "echo", "fable", "nova",
                 "onyx", "shimmer"]
EDITABLE = {"tts_provider", "voice", "active", "cadence_per_week"}
SAMPLE_RE = re.compile(r"^(openai|elevenlabs)-[a-z0-9-]{1,40}\.mp3$")


class SettingsError(ValueError):
    pass


def status(cfg, db) -> dict:
    from . import tts, video
    from .approvals import missing_setup
    tools = video.tools_status(cfg)
    chans = []
    for cid, ch in video.channels(cfg).items():
        chans.append({"id": cid, "name": ch.get("name"), "language": ch.get("language"), "format": ch.get("format"),
                      "active": bool(ch.get("active")), "cadence_per_week": ch.get("cadence_per_week") or 0,
                      "tts_provider": tts.provider_of(ch), "voice": ch.get("voice") or ""})
    med = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM medias GROUP BY status")}
    vids = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM videos GROUP BY status")}
    return {"tools": {k: bool(v) for k, v in tools.items()},
            "keys": {"openai": bool(os.environ.get("OPENAI_API_KEY")), "elevenlabs": bool(os.environ.get("ELEVENLABS_API_KEY")),
                     "youtube": not missing_setup("youtube_upload")},
            "channels": chans, "medias": med, "videos": vids, "openai_voices": OPENAI_VOICES}


def voices(provider: str) -> list[dict]:
    from . import tts
    if provider == "openai":
        return [{"id": v, "name": v, "french": False, "info": "recommandée" if v in ("marin", "cedar") else ""}
                for v in OPENAI_VOICES]
    if provider != "elevenlabs":
        raise SettingsError("Fournisseur inconnu")
    try:
        out = tts.elevenlabs_voices()
    except tts.TTSError as e:
        raise SettingsError(str(e)) from None
    return [{"id": v["id"], "name": v["name"], "french": v["french"],
             "info": " · ".join(x for x in (v["gender"], v["age"], v["accent"], v["use"], v["category"]) if x)} for v in out]


def sample(cfg, db, channel_id: str, provider: str, voice: str) -> str:
    """Lit la phrase d'essai avec cette voix (coût réservé, cache) ; renvoie le nom du fichier MP3."""
    from . import tts, video
    if provider not in tts.PROVIDERS or not voice or len(voice) > 64 or not re.fullmatch(r"[A-Za-z0-9_-]+", voice):
        raise SettingsError("Voix invalide")
    ch = dict(video.channel(cfg, channel_id))
    ch.update(tts_provider=provider, voice=voice)
    name = f"{provider}-{video.slugify(voice)[:40]}.mp3"
    out = video.videos_dir(cfg) / "essais-voix" / name
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        tts.speaker(cfg, db, "proprietaire", None, ch)(tts.SAMPLE, 0, out)
    except tts.TTSError as e:
        raise SettingsError(str(e)) from None
    return name


def sample_file(cfg, name: str):
    from .video import videos_dir
    if not SAMPLE_RE.match(name or ""):
        raise SettingsError("Fichier inconnu")
    p = videos_dir(cfg) / "essais-voix" / name
    if not p.is_file():
        raise SettingsError("Fichier inconnu")
    return p


def save_channel(cfg, channel_id: str, changes: dict) -> dict:
    """Enregistre les réglages locaux d'une chaîne (config.json) et les applique au moteur en cours."""
    from . import tts, video
    video.channel(cfg, channel_id)                          # chaîne existante, sinon VideoError
    clean = {}
    for k, v in (changes or {}).items():
        if k not in EDITABLE:
            continue
        if k == "tts_provider":
            if v not in tts.PROVIDERS:
                raise SettingsError("Fournisseur de voix inconnu")
        elif k == "voice":
            v = str(v or "").strip()
            if v and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", v):
                raise SettingsError("Identifiant de voix invalide")
        elif k == "active":
            v = bool(v)
        elif k == "cadence_per_week":
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise SettingsError("Cadence invalide") from None
            if not 0 <= v <= 14:
                raise SettingsError("Cadence : de 0 à 14 vidéos par semaine")
            v = int(v) if v == int(v) else v
        clean[k] = v
    if clean.get("tts_provider") == "elevenlabs" and "voice" in clean and not clean["voice"]:
        raise SettingsError("Choisis une voix ElevenLabs")
    path = cfg.root / "config.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data.setdefault("video", {}).setdefault("channels", {}).setdefault(channel_id, {}).update(clean)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)                                    # écriture atomique : jamais de config.json à moitié écrit
    live = cfg.data.setdefault("video", {}).setdefault("channels", {})
    live.setdefault(channel_id, {}).update(clean)            # appliqué au moteur en cours
    return {k: v for k, v in video.channel(cfg, channel_id).items() if k in EDITABLE}
