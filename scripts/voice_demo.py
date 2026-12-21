"""
voice_demo.py — hear Luca's Sprachnotiz voice without touching WhatsApp.

Synthesizes a sample morning update with the configured voice (config.GOOGLE_TTS_VOICE,
with the female fallback chain) and writes it to voice_demo.ogg in the repo root.
Open the file to listen (macOS: `open voice_demo.ogg` plays it in QuickTime/VLC).

Prerequisite: the Cloud Text-to-Speech API must be enabled on the Google project
(same service account as speech-to-text):
  https://console.developers.google.com/apis/api/texttospeech.googleapis.com/overview?project=456089190078

Run:  source .venv/bin/activate && python -m scripts.voice_demo
"""

SAMPLE = (
    "Guten Morgen! Hier ist dein Überblick für heute. Um halb vier hat Tom "
    "Fußballtraining, denk an die Sportsachen. Der Kita-Beitrag ist bis Freitag "
    "fällig, das hab ich auf dem Schirm und erinnere dich morgen nochmal. Und "
    "Markus hat sich um die Reifen gekümmert — das ist erledigt. Das war's schon, "
    "hab einen guten Tag!"
)


def main():
    from src.voice import synthesize, opus_duration_s
    import src.voice as voice
    audio = synthesize(SAMPLE)
    if not audio:
        print("Synthese fehlgeschlagen. Häufigste Ursache: die Text-to-Speech-API ist "
              "im Google-Projekt noch nicht aktiviert (Link oben in der Datei). "
              "Details stehen in der events-Tabelle (voicedbg:tts:*).")
        return
    out = "voice_demo.ogg"
    with open(out, "wb") as f:
        f.write(audio)
    print(f"OK: {out} geschrieben — {len(audio)} Bytes, "
          f"~{opus_duration_s(audio):.0f}s, Stimme: {voice._tts_working_voice}")
    print("Anhören: open voice_demo.ogg")


if __name__ == "__main__":
    main()
