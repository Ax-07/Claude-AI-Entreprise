"""Voix off des vidéos : synthèse vocale par OpenAI ou ElevenLabs (au choix, par chaîne).

- Fournisseur et voix se règlent par chaîne : `tts_provider` (« openai » ou « elevenlabs ») et `voice`, dans
  catalogue/chaines/<id>.json ou, sans toucher aux fichiers versionnés, dans config.json > video.channels.<id>
  (commande `voix-choisir`).
- ElevenLabs (voix bien plus naturelles en français) : facturé au caractère ; le coût est donc connu AVANT l'appel et
  réservé exactement. Chaque scène est lue avec le texte des scènes voisines (`previous_text` / `next_text`) : la voix
  garde une intonation continue d'une scène à l'autre au lieu de « repartir à zéro ».
- OpenAI : les voix sont optimisées pour l'anglais (marin et cedar sont les meilleures) ; le coût est estimé sur la
  durée de l'audio produit.
- Le coût maximal est RÉSERVÉ avant chaque appel, avec les mêmes plafonds stricts que les appels au modèle (audit
  FIN-01). Une erreur ne coûte rien (réservation libérée).
- Cache : un même texte, avec la même voix et le même contexte, n'est jamais payé deux fois.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

TTS_URL = "https://api.openai.com/v1/audio/speech"
DEFAULT_MODEL = "gpt-4o-mini-tts"
DEFAULT_VOICE = "marin"                 # OpenAI : marin et cedar sont les voix recommandées pour la qualité
SAFETY = 2.0                            # OpenAI : la réservation couvre deux fois la durée estimée

EL_BASE = "https://api.elevenlabs.io/v1"
EL_MODEL = "eleven_multilingual_v2"
EL_CONTEXT_MODELS = ("eleven_multilingual", "eleven_turbo", "eleven_flash")   # acceptent previous_text / next_text
EL_SETTINGS = {"stability": 0.45, "similarity_boost": 0.8, "style": 0.15, "use_speaker_boost": True}
PROVIDERS = ("openai", "elevenlabs")


class TTSError(RuntimeError):
    pass


def _detail(e) -> str:
    """Message d'erreur lisible renvoyé par le fournisseur (ex. ElevenLabs : permission manquante), sans la clé."""
    try:
        raw = e.read().decode("utf-8", "replace") if e.fp else ""
    except Exception:
        return ""
    try:
        d = json.loads(raw).get("detail", raw)
    except (ValueError, AttributeError):
        return raw[:300]
    if isinstance(d, dict):
        return " — ".join(str(d.get(k)) for k in ("status", "message") if d.get(k))[:300]
    return str(d)[:300]


PERMISSIONS_HELP = ("Sur elevenlabs.io › Developers › API Keys, modifie ta clé : active au moins « Text to Speech » "
                    "et « Voices » (lecture), ou désactive la restriction de la clé. Puis redémarre le moteur si tu as "
                    "changé de clé.")


def _post(url: str, body: dict, headers: dict, timeout: int) -> bytes:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers={"content-type": "application/json", **headers}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _get(url: str, headers: dict, timeout: int = 30) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
        return r.read()


def provider_of(ch: dict) -> str:
    p = str(ch.get("tts_provider") or "openai").lower()
    return p if p in PROVIDERS else "openai"


def settings(cfg, ch: dict) -> dict:
    provider = provider_of(ch)
    if provider == "elevenlabs":
        return {"provider": provider, "voice": str(ch.get("voice") or ""),
                "model": str(ch.get("tts_model") or cfg.get("video", "elevenlabs_model", default=EL_MODEL) or EL_MODEL),
                "voice_settings": {**EL_SETTINGS, **(ch.get("voice_settings") or {})},
                "language": str(ch.get("language") or "")[:2],
                "usd_per_1k_chars": float(cfg.get("prices", "elevenlabs_usd_per_1k_chars", default=0.10) or 0.10)}
    return {"provider": provider, "model": cfg.get("video", "tts_model", default=DEFAULT_MODEL) or DEFAULT_MODEL,
            "voice": str(ch.get("voice") or DEFAULT_VOICE),
            "instructions": str(ch.get("voice_instructions") or ""),
            "usd_per_minute": float(cfg.get("prices", "tts_usd_per_minute", default=0.015) or 0.015)}


def estimate_usd(text: str, usd_per_minute: float) -> float:
    from .video import WORDS_PER_SECOND, _words
    minutes = _words(text) / WORDS_PER_SECOND / 60
    return round(max(0.001, minutes * usd_per_minute * SAFETY), 6)


def chars_usd(text: str, usd_per_1k: float) -> float:
    return round(len(text) / 1000 * usd_per_1k, 6)


def _key(provider: str) -> str:
    return os.environ.get("ELEVENLABS_API_KEY" if provider == "elevenlabs" else "OPENAI_API_KEY", "")


def _call(send, url: str, body: dict, headers: dict) -> bytes:
    audio = None
    for attempt in range(3):
        try:
            audio = send(url, body, headers, 120)
            break
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503) and attempt < 2:
                time.sleep(4 * (attempt + 1)); continue
            detail = _detail(e)
            if e.code == 401:
                help_ = PERMISSIONS_HELP if "elevenlabs" in url else "vérifie la clé dans .env"
                raise TTSError(f"synthèse vocale refusée (401) : clé invalide ou sans permission"
                               f"{' (' + detail + ')' if detail else ''}. {help_}") from None
            raise TTSError(f"synthèse vocale refusée ({e.code}) : {detail}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if attempt < 2:
                time.sleep(4 * (attempt + 1)); continue
            raise TTSError(f"synthèse vocale injoignable : {e}") from None
    if not audio:
        raise TTSError("synthèse vocale : réponse vide")
    return audio


def speaker(cfg, db, agent: str, task_id, ch: dict, transport=None, duration=None, narrations=None):
    """Renvoie speak(texte, n°scène, fichier_mp3) pour video.render. `narrations` : textes de toutes les scènes (contexte
    d'intonation pour ElevenLabs). Lève TTSError si la clé ou la voix manque."""
    from .llm import BudgetGuard
    from .video import media_duration, videos_dir
    st = settings(cfg, ch)
    key = _key(st["provider"])
    if not key and transport is None:
        name = "ELEVENLABS_API_KEY" if st["provider"] == "elevenlabs" else "OPENAI_API_KEY"
        raise TTSError(f"voix off impossible : {name} absente de .env (voix {st['provider']} de la chaîne)")
    if st["provider"] == "elevenlabs" and not st["voice"]:
        raise TTSError("voix ElevenLabs non choisie pour la chaîne : `python -m ai_studio voix-essai` puis `voix-choisir`")
    guard = BudgetGuard(cfg, db)
    send = transport or _post
    measure = duration or (lambda p: media_duration(cfg, p))
    cache = videos_dir(cfg) / "cache_voix"
    texts = [" ".join(str(t or "").split()) for t in (narrations or [])]

    def speak(text: str, idx: int, out: Path) -> None:
        prev_t = texts[idx - 1] if 0 < idx <= len(texts) else ""
        next_t = texts[idx + 1] if idx + 1 < len(texts) else ""
        if st["provider"] == "elevenlabs":
            body = {"text": text, "model_id": st["model"], "voice_settings": st["voice_settings"]}
            if st["model"].startswith(EL_CONTEXT_MODELS):
                if prev_t:
                    body["previous_text"] = prev_t
                if next_t:
                    body["next_text"] = next_t
            url = f"{EL_BASE}/text-to-speech/{urllib.parse.quote(st['voice'])}?output_format=mp3_44100_128"
            headers = {"xi-api-key": key, "accept": "audio/mpeg"}
            usd_max = round(chars_usd(text, st["usd_per_1k_chars"]) * 1.05 + 0.0005, 6)
        else:
            body = {"model": st["model"], "voice": st["voice"], "input": text, "response_format": "mp3"}
            if st["instructions"]:
                body["instructions"] = st["instructions"]
            url, headers = TTS_URL, {"authorization": f"Bearer {key}"}
            usd_max = estimate_usd(text, st["usd_per_minute"])
        sig = hashlib.sha256(json.dumps([st["provider"], url, body]).encode()).hexdigest()   # clé API jamais dans le cache
        cached = cache / f"{sig}.mp3"
        if cached.is_file() and cached.stat().st_size > 0:
            shutil.copyfile(cached, out)
            return
        rid = guard.reserve_fixed(agent, task_id, f"{st['provider']}:{st['model']}", usd_max)
        try:
            audio = _call(send, url, body, headers)
        except BaseException:
            guard.release(rid)                     # rien de produit : rien à payer (une erreur 4xx n'est pas facturée)
            raise
        out.write_bytes(audio)
        if st["provider"] == "elevenlabs":
            usd = chars_usd(text, st["usd_per_1k_chars"])
        else:
            try:
                usd = measure(out) / 60 * st["usd_per_minute"]
            except Exception:                      # audio payé mais illisible : on compte l'estimation, pas zéro
                usd = estimate_usd(text, st["usd_per_minute"]) / SAFETY
        guard.settle_fixed(rid, agent, task_id, f"{st['provider']}:{st['model']}", usd, len(text))
        cache.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(out, cached)

    return speak


# ---------------------------------------------------------------- voix ElevenLabs du compte (choix par le propriétaire)
def elevenlabs_voices(get=None) -> list[dict]:
    key = _key("elevenlabs")
    if not key and get is None:
        raise TTSError("ELEVENLABS_API_KEY absente de .env")
    try:
        raw = (get or _get)(f"{EL_BASE}/voices", {"xi-api-key": key})
    except urllib.error.HTTPError as e:
        detail = _detail(e)
        hint = PERMISSIONS_HELP if e.code in (401, 403) else "réessaie dans un moment"
        raise TTSError(f"liste des voix refusée ({e.code}){' : ' + detail if detail else ''}. {hint}") from None
    voices = json.loads(raw.decode("utf-8")).get("voices", [])
    out = []
    for v in voices:
        lab = v.get("labels") or {}
        langs = {str(x.get("language", "")).lower() for x in (v.get("verified_languages") or []) if isinstance(x, dict)}
        out.append({"id": v.get("voice_id"), "name": v.get("name"), "category": v.get("category", ""),
                    "accent": lab.get("accent", ""), "gender": lab.get("gender", ""), "age": lab.get("age", ""),
                    "use": lab.get("use_case") or lab.get("use case") or "", "description": lab.get("description", ""),
                    "french": "fr" in langs or "french" in str(lab.get("accent", "")).lower()
                              or str(lab.get("language", "")).lower() in ("fr", "french")})
    return sorted(out, key=lambda v: (not v["french"], v["name"] or ""))


SAMPLE = ("Votre fiche Google affiche-t-elle encore vos horaires de l'été ? C'est l'erreur la plus fréquente chez les "
          "commerçants, et elle se corrige en deux minutes. Ouvrez votre fiche, vérifiez les horaires exceptionnels, "
          "et pensez aux jours fériés.")
