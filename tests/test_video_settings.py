"""Panneau « Studio vidéo » du tableau de bord : état, choix de la voix, essai d'écoute, chaîne active, cadence.

Aucun appel réseau : la synthèse vocale est simulée. Les clés API ne sortent jamais vers le navigateur.
"""
import json
import os
import unittest.mock

from test_server import ServerBase

from ai_studio import tts, video

CHANNEL = {"name": "Studio Test", "language": "fr", "format": "short", "voice": "marin", "active": False,
           "cadence_per_week": 2, "privacy": "private"}


class VideoSettingsApiTest(ServerBase):
    def setUp(self):
        super().setUp()
        d = self.dir / "catalogue" / "chaines"
        d.mkdir(parents=True)
        (d / "test-fr.json").write_text(json.dumps(CHANNEL), encoding="utf-8")
        for k in ("ELEVENLABS_API_KEY", "YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN"):
            os.environ.pop(k, None)

    def test_status_never_leaks_keys(self):
        os.environ["ELEVENLABS_API_KEY"] = "sk_secret_a_ne_pas_montrer"
        code, data, _ = self.req("GET", "/api/video/settings")
        self.assertEqual(code, 200)
        self.assertEqual((data["keys"]["elevenlabs"], data["keys"]["openai"], data["keys"]["youtube"]), (True, False, False))
        self.assertNotIn("sk_secret", json.dumps(data))
        ch = next(c for c in data["channels"] if c["id"] == "test-fr")
        self.assertEqual((ch["tts_provider"], ch["voice"], ch["active"]), ("openai", "marin", False))
        self.assertIn("marin", data["openai_voices"])

    def test_save_channel_writes_config_and_applies_immediately(self):
        code, data, _ = self.post("/api/video/channel/test-fr", {"tts_provider": "elevenlabs", "voice": "Xb7hH8MSUJpSbSDYk0k2",
                                                                 "active": True, "cadence_per_week": "3",
                                                                 "privacy": "public", "token_env": "AUTRE"})
        self.assertEqual(code, 200, data)
        saved = json.loads((self.dir / "config.json").read_text(encoding="utf-8"))["video"]["channels"]["test-fr"]
        self.assertEqual(saved, {"tts_provider": "elevenlabs", "voice": "Xb7hH8MSUJpSbSDYk0k2", "active": True,
                                 "cadence_per_week": 3})          # visibilité et jeton : jamais modifiables d'ici
        ch = video.channel(self.cfg, "test-fr")                  # moteur en cours : sans redémarrage
        self.assertEqual((ch["tts_provider"], ch["active"], ch["privacy"]), ("elevenlabs", True, "private"))

    def test_invalid_settings_are_refused(self):
        for body in ({"tts_provider": "inconnu"}, {"cadence_per_week": 99}, {"voice": "../../etc"},
                     {"tts_provider": "elevenlabs", "voice": ""}):
            code, data, _ = self.post("/api/video/channel/test-fr", body)
            self.assertEqual(code, 400, body)
        code, _, _ = self.post("/api/video/channel/inconnue", {"active": True})
        self.assertEqual(code, 400)
        self.assertFalse((self.dir / "config.json").exists() and "channels" in
                         json.loads((self.dir / "config.json").read_text(encoding="utf-8")).get("video", {}))

    def test_voice_lists(self):
        code, data, _ = self.req("GET", "/api/video/voices?provider=openai")
        self.assertEqual(code, 200)
        self.assertIn("marin", [v["id"] for v in data])
        code, data, _ = self.req("GET", "/api/video/voices?provider=elevenlabs")       # pas de clé : message clair
        self.assertEqual(code, 400)
        self.assertIn("ELEVENLABS_API_KEY", data["error"])
        os.environ["ELEVENLABS_API_KEY"] = "cle"
        listing = {"voices": [{"voice_id": "fr1", "name": "Léa", "labels": {"accent": "french"}}]}
        with unittest.mock.patch.object(tts, "_get", lambda url, headers, timeout=30: json.dumps(listing).encode()):
            code, data, _ = self.req("GET", "/api/video/voices?provider=elevenlabs")
        self.assertEqual((code, data[0]["id"], data[0]["french"]), (200, "fr1", True))

    def test_listen_sample_costs_once_and_serves_only_samples(self):
        os.environ["ELEVENLABS_API_KEY"] = "cle"
        calls = []
        def fake_post(url, body, headers, timeout):
            calls.append(url)
            return b"ID3-fake-mp3"
        with unittest.mock.patch.object(tts, "_post", fake_post):
            code, data, _ = self.post("/api/video/sample", {"channel": "test-fr", "provider": "elevenlabs", "voice": "fr1"})
            self.assertEqual(code, 200, data)
            self.post("/api/video/sample", {"channel": "test-fr", "provider": "elevenlabs", "voice": "fr1"})
        self.assertEqual(len(calls), 1)                          # réécoute gratuite (cache)
        code, raw, r = self.req("GET", data["url"])
        self.assertEqual((code, r.getheader("Content-Type"), raw), (200, "audio/mpeg", "ID3-fake-mp3"))
        cost = self.db.one("SELECT agent, usd FROM costs")
        self.assertEqual(cost["agent"], "proprietaire")
        self.assertAlmostEqual(cost["usd"], len(tts.SAMPLE) / 1000 * 0.10)
        for bad in ("/api/video/sample/..%2F..%2Fconfig.json", "/api/video/sample/secret.txt"):
            self.assertEqual(self.req("GET", bad)[0], 400)
        code, _, _ = self.post("/api/video/sample", {"channel": "test-fr", "provider": "elevenlabs", "voice": "a/b"})
        self.assertEqual(code, 400)

    def test_protected_like_the_rest_of_the_dashboard(self):
        self.assertIn(self.req("GET", "/api/video/settings", session=False)[0], (401, 403))
        code, _, _ = self.req("POST", "/api/video/channel/test-fr", {"active": True})      # sans en-tête anti-CSRF
        self.assertIn(code, (401, 403))
        self.assertFalse((self.dir / "config.json").exists())
