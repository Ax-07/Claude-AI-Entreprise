"""Studio vidéo, deuxième étape : voix ElevenLabs, médiathèque (captures de l'app) et scène « screen ».

Aucun appel réseau : ElevenLabs et le navigateur sont simulés. Le rendu utilise le vrai ffmpeg s'il est installé.
"""
import json
import os
import struct
import unittest
import unittest.mock
import urllib.error
import zlib
from pathlib import Path

from test_core import Base
from test_video import CHANNEL, HAS_FFMPEG, VideoBase, fake_voice, storyboard

from ai_studio import approvals, captures, medias, tts, video
from ai_studio.tools import run_tool


def png(path: Path, w=160, h=100, color=(30, 60, 120)) -> Path:
    raw = b"".join(b"\x00" + bytes(color) * w for _ in range(h))
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    return path


class ElevenLabsTest(VideoBase):
    def channel(self, **kw):
        return {**self.ch, "tts_provider": "elevenlabs", "voice": "voixFR123", **kw}

    def test_request_cost_context_and_cache(self):
        calls = []

        def transport(url, body, headers, timeout):
            calls.append((url, body, headers))
            return b"ID3-mp3"
        tid = self.db.add_task("t", "video")
        texts = ["Bonjour à tous.", "Voici le conseil du jour.", "À bientôt."]
        os.environ["ELEVENLABS_API_KEY"] = "cle-test"
        speak = tts.speaker(self.cfg, self.db, "video", tid, self.channel(), transport=transport, narrations=texts)
        out = self.dir / "a.mp3"
        speak(texts[1], 1, out)
        speak(texts[1], 1, out)                                     # cache : un seul appel payé
        self.assertEqual(len(calls), 1)
        url, body, headers = calls[0]
        self.assertIn("/text-to-speech/voixFR123", url)
        self.assertEqual(headers["xi-api-key"], "cle-test")
        self.assertEqual((body["model_id"], body["previous_text"], body["next_text"]),
                         ("eleven_multilingual_v2", texts[0], texts[2]))   # intonation continue entre les scènes
        self.assertAlmostEqual(self.db.task_cost(tid), len(texts[1]) / 1000 * 0.10)   # prix au caractère, exact
        self.assertNotIn("cle-test", json.dumps(sorted(os.listdir(video.videos_dir(self.cfg) / "cache_voix"))))
        self.assertEqual(self.db.one("SELECT model FROM costs")[0], "elevenlabs:eleven_multilingual_v2")

    def test_errors_cost_nothing_and_missing_voice_is_explained(self):
        def refuse(url, body, headers, timeout):
            raise urllib.error.HTTPError(url, 401, "unauthorized", {}, None)
        speak = tts.speaker(self.cfg, self.db, "video", None, self.channel(), transport=refuse)
        with self.assertRaises(tts.TTSError) as e:
            speak("Bonjour", 0, self.dir / "x.mp3")
        self.assertIn("clé invalide ou sans permission", str(e.exception))
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM costs")[0], 0)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM budget_reservations")[0], 0)
        with self.assertRaises(tts.TTSError):
            tts.speaker(self.cfg, self.db, "video", None, self.channel(voice=""), transport=refuse)

    def test_local_choice_overrides_versioned_channel(self):
        self.cfg.data["video"]["channels"] = {"test-fr": {"tts_provider": "elevenlabs", "voice": "abc"}}
        ch = video.channel(self.cfg, "test-fr")
        self.assertEqual((ch["tts_provider"], ch["voice"], ch["name"]), ("elevenlabs", "abc", "Studio Test"))

    def test_voice_list_puts_french_first(self):
        data = {"voices": [
            {"voice_id": "en1", "name": "Adam", "labels": {"accent": "american"}},
            {"voice_id": "fr1", "name": "Léa", "labels": {"accent": "french", "gender": "female"}},
            {"voice_id": "fr2", "name": "Hugo", "verified_languages": [{"language": "fr"}], "labels": {}}]}
        voices = tts.elevenlabs_voices(get=lambda url, headers, timeout=30: json.dumps(data).encode())
        self.assertEqual([v["id"] for v in voices], ["fr2", "fr1", "en1"])
        self.assertTrue(voices[0]["french"] and voices[1]["french"] and not voices[2]["french"])

    def test_permission_errors_are_explained(self):
        """Cas réel du 29/11 : clé ElevenLabs restreinte (par défaut) → 401 sur la liste des voix."""
        import io
        body = json.dumps({"detail": {"status": "missing_permissions", "message":
                                      "The API key you used is missing the permission voices_read."}}).encode()
        def refuse(url, headers, timeout=30):
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(body))
        with self.assertRaises(tts.TTSError) as e:
            tts.elevenlabs_voices(get=refuse)
        msg = str(e.exception)
        self.assertIn("missing_permissions", msg)
        self.assertIn("voices_read", msg)
        self.assertIn("Voices", msg)                                  # quoi activer, et où
        def refuse_tts(url, b, headers, timeout):
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(body.replace(b"voices_read", b"text_to_speech")))
        speak = tts.speaker(self.cfg, self.db, "video", None, self.channel(), transport=refuse_tts)
        with self.assertRaises(tts.TTSError) as e:
            speak("Bonjour", 0, self.dir / "x.mp3")
        self.assertIn("text_to_speech", str(e.exception))
        self.assertIn("Text to Speech", str(e.exception))

    def test_voix_choisir_writes_config_json(self):
        from ai_studio.__main__ import cmd_voix_choisir
        import argparse
        cmd_voix_choisir(self.cfg, self.db, argparse.Namespace(chaine="test-fr", voix="fr2", fournisseur="elevenlabs"))
        data = json.loads((self.cfg.root / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(data["video"]["channels"]["test-fr"], {"tts_provider": "elevenlabs", "voice": "fr2"})


class MediaLibraryTest(VideoBase):
    def test_image_sizes(self):
        self.assertEqual(medias.image_size(png(self.dir / "a.png", 320, 200)), (320, 200))
        jpg = self.dir / "b.jpg"                                    # JPEG minimal : SOI, APP0, SOF0 (taille), EOI
        sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, 480, 640, 1) + b"\x01\x11\x00"
        jpg.write_bytes(b"\xff\xd8" + b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + b"\x00" * 9 + sof + b"\xff\xd9")
        self.assertEqual(medias.image_size(jpg), (640, 480))
        (self.dir / "c.png").write_bytes(b"pas une image")
        self.assertIsNone(medias.image_size(self.dir / "c.png"))

    def test_owner_capture_waits_for_validation_then_becomes_usable(self):
        png(medias.inbox(self.cfg) / "ecran_commande.png")
        (medias.inbox(self.cfg) / "notes.txt").write_text("ignoré")
        [mid] = medias.scan_inbox(self.cfg, self.db)
        self.assertEqual(medias.scan_inbox(self.cfg, self.db), [])                 # rangée : pas de doublon
        self.assertFalse((medias.inbox(self.cfg) / "ecran_commande.png").exists())
        self.assertIsNone(medias.get_approved(self.db, mid))                         # pas encore utilisable
        a = self.db.pending_approvals()[0]
        self.assertEqual((a["action"], a["agent"]), ("media", "systeme"))
        msg = approvals.decide(self.cfg, self.db, a["id"], True, "Écran de suivi des commandes")
        self.assertIn("utilisable", msg)
        m = medias.get_approved(self.db, mid)
        self.assertEqual(m["title"], "Écran de suivi des commandes")
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM tasks")[0], 0)            # aucune tâche à un agent inexistant
        self.assertIn(f"n°{mid}", run_tool("list_media", self.ctx(), {}))

    def test_refused_or_modified_capture_is_never_used(self):
        png(medias.inbox(self.cfg) / "a.png")
        png(medias.inbox(self.cfg) / "b.png", color=(200, 0, 0))
        a_id, b_id = medias.scan_inbox(self.cfg, self.db)
        appr = {json.loads(a["payload"])["media_id"]: a["id"] for a in self.db.pending_approvals()}
        approvals.decide(self.cfg, self.db, appr[a_id], False, "on voit un email")
        self.assertIsNone(medias.get_approved(self.db, a_id))
        f = Path(self.db.one("SELECT file FROM medias WHERE id=?", (b_id,))[0])
        f.write_bytes(f.read_bytes() + b"x")                                          # modifiée avant validation
        self.assertIn("modifiée", approvals.decide(self.cfg, self.db, appr[b_id], True))
        self.assertIsNone(medias.get_approved(self.db, b_id))

    def test_screen_scene_requires_an_approved_image(self):
        sb = storyboard()
        sb["scenes"].insert(1, {"type": "screen", "media": 99, "title": "L'app", "narration": "Voici l'app."})
        self.assertEqual(video.validate(sb, self.ch)[0], [])
        errors, files = video.check_medias(self.db, sb)
        self.assertTrue(errors and not files)
        out = run_tool("render_video", self.ctx(), {"storyboard": self.write_sb(sb)})
        self.assertIn("non validée", out)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM costs")[0], 0)
        bad = storyboard()
        bad["scenes"].insert(1, {"type": "screen", "media": "1", "focus": "partout", "zoom": 3, "narration": "x"})
        e = " ".join(video.validate(bad, self.ch)[0])
        self.assertIn("numéro d'une image", e)
        self.assertIn("focus inconnu", e)
        self.assertIn("zoom", e)

    def test_owner_preview_serves_only_the_untouched_image(self):
        from ai_studio import server
        png(medias.inbox(self.cfg) / "a.png")
        medias.scan_inbox(self.cfg, self.db)
        a = self.db.pending_approvals()[0]
        data, ctype = server.media_preview(self.cfg, self.db, a["id"])
        self.assertEqual(ctype, "image/png")
        f = Path(json.loads(a["payload"])["file"])
        f.write_bytes(b"autre")
        with self.assertRaises(server.ApiError) as e:
            server.media_preview(self.cfg, self.db, a["id"])
        self.assertEqual(e.exception.status, 409)


class AutoCapturesTest(VideoBase):
    def test_demo_data_only_and_auto_approval(self):
        """Les captures automatiques photographient une base de démonstration, jamais la vraie."""
        self.db.run("INSERT INTO prospects(email, name, company, source, created_at, updated_at) "
                    "VALUES ('vrai.client@entreprise.fr','Vrai Client','Vraie SARL','https://x.fr',datetime('now'),datetime('now'))")
        seen = []

        def fake_shot(cfg, browser, url, out, size=(1600, 1000), timeout=90):
            import urllib.request
            from http.cookiejar import CookieJar
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
            opener.open(url).read()                                              # lien d'accès → cookie → page
            base = url.split("/?")[0]
            seen.append(opener.open(base + "/api/prospects").read().decode("utf-8"))
            png(out, 1600, 1000)
        with unittest.mock.patch.object(captures, "_shot", fake_shot):
            ids = captures.capture_app(self.cfg, self.db, browser="navigateur", echo=lambda *a: None)
        self.assertEqual(len(ids), len(captures.VIEWS))
        self.assertTrue(all("Boulangerie Exemple" in s for s in seen))
        self.assertFalse(any("Vrai Client" in s or "vrai.client" in s for s in seen))      # la vraie base n'est jamais lue
        rows = self.db.q("SELECT key, status, source, width FROM medias ORDER BY id")
        self.assertTrue(all((r["status"], r["source"], r["width"]) == ("approved", "auto", 1600) for r in rows))
        # nouvelle capture : mêmes lignes mises à jour, vues retirées écartées
        self.db.run("INSERT INTO medias(key, file, title, source, status, sha256, created_at, updated_at) "
                    "VALUES ('auto-ancienne','x','Ancienne','auto','approved','0',datetime('now'),datetime('now'))")
        with unittest.mock.patch.object(captures, "_shot", fake_shot):
            captures.capture_app(self.cfg, self.db, browser="navigateur", echo=lambda *a: None)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM medias WHERE source='auto' AND status='approved'")[0],
                         len(captures.VIEWS))
        self.assertEqual(self.db.one("SELECT status FROM medias WHERE key='auto-ancienne'")[0], "rejected")


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg absent")
class ScreenRenderTest(VideoBase):
    def test_render_with_screenshot_scene(self):
        f = png(medias.medias_dir(self.cfg) / "auto" / "app.png", 1600, 1000)
        mid = medias.register(self.cfg, self.db, f, "Tableau de bord", "", "auto", key="auto-app", status="approved")
        sb = storyboard()
        sb["scenes"].insert(1, {"type": "screen", "media": mid, "title": "Le tableau de bord", "focus": "top-left",
                                "zoom": 1.4, "narration": "Voici le tableau de bord où chaque agent rend compte de son travail."})
        ctx = self.ctx()
        with unittest.mock.patch.object(tts, "speaker", lambda *a, **k: fake_voice):
            out = run_tool("render_video", ctx, {"storyboard": self.write_sb(sb)})
        self.assertIn("Contrôle qualité OK", out, out)
        v = self.db.one("SELECT file FROM videos WHERE status='rendered'")
        self.assertTrue(Path(v[0]).is_file())


if __name__ == "__main__":
    unittest.main()
