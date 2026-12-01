from pathlib import Path

import pytest

from recorder_worker.config import Config, Paths
from recorder_worker.queue import Queue
from recorder_worker.steps.merge import is_echo, merge_tracks, to_markdown
from recorder_worker.steps.transcribe import _split_segment, clean_segments, is_hallucination


def tok(text, a, b):
    return {"text": text, "offsets": {"from": a, "to": b}}


def test_split_segment_projects_vad_timeline():
    # Segmento real 10s-20s; tokens en línea de tiempo VAD (0-1000ms)
    seg = {
        "offsets": {"from": 10000, "to": 20000},
        "text": " Hola a todos. Empecemos la reunión ahora.",
        "tokens": [tok("[_BEG_]", 0, 0), tok(" Hola", 0, 100), tok(" a", 100, 200), tok(" todos", 200, 400),
                   tok(".", 400, 500), tok(" Empecemos", 500, 700), tok(" la", 700, 800),
                   tok(" reunión", 800, 900), tok(" ahora", 900, 950), tok(".", 950, 1000)],
    }
    parts = _split_segment(seg)
    assert [p["text"] for p in parts] == ["Hola a todos.", "Empecemos la reunión ahora."]
    assert parts[0]["start"] == 10.0 and parts[-1]["end"] == 20.0
    assert 14.0 < parts[1]["start"] < 16.0  # 500/1000 → mitad del rango


def test_split_does_not_cut_numbers():
    seg = {"offsets": {"from": 0, "to": 3000}, "text": " Soporta 5.000 usuarios sin errores.",
           "tokens": [tok(" Soporta", 0, 100), tok(" 5", 100, 200), tok(".", 200, 250), tok("000", 250, 300),
                      tok(" usuarios", 300, 400), tok(" sin", 400, 500), tok(" errores", 500, 600), tok(".", 600, 700)]}
    assert [p["text"] for p in _split_segment(seg)] == ["Soporta 5.000 usuarios sin errores."]


def test_hallucinations_and_repeats():
    assert is_hallucination("Subtítulos realizados por la comunidad de Amara.org")
    assert is_hallucination("¡Gracias por ver el video!")
    assert is_hallucination("[BLANK_AUDIO]")
    assert not is_hallucination("Gracias por ver el informe, Carlos, lo revisamos el jueves.")
    segs = [{"start": i, "end": i + 1, "text": "Vale."} for i in range(5)]
    assert len(clean_segments(segs)) == 2


def test_echo_removed_but_real_speech_kept():
    system = [{"start": 6.9, "end": 11.8, "text": "Gracias. El equipo de backend terminó la integración."}]
    echo = {"start": 6.3, "end": 11.8, "text": "Gracias, el equipo de backend terminó la integración."}
    mine = {"start": 12.0, "end": 15.0, "text": "Perfecto, ¿y las pruebas de carga?"}
    short = {"start": 7.0, "end": 7.5, "text": "Sí."}
    assert is_echo(echo, system)
    assert not is_echo(mine, system)
    assert not is_echo(short, system)
    merged, n = merge_tracks({"mic": [echo, mine], "system": system})
    assert n == 1
    assert [m["speaker"] for m in merged] == ["Participantes", "Yo"]


def test_markdown_groups_turns():
    segs = [{"start": 0, "end": 2, "speaker": "Yo", "text": "Hola."},
            {"start": 2.5, "end": 4, "speaker": "Yo", "text": "¿Empezamos?"},
            {"start": 5, "end": 6, "speaker": "Participantes", "text": "Sí."}]
    md = to_markdown("T", segs)
    assert "**[00:00:00] Yo:** Hola. ¿Empezamos?" in md
    assert "**[00:00:05] Participantes:** Sí." in md


def test_queue_lifecycle(tmp_path: Path):
    q = Queue(tmp_path / "q.db")
    assert q.add("s1", tmp_path)
    assert not q.add("s1", tmp_path)  # idempotente
    assert q.next_ready()["session_id"] == "s1"
    q.running("s1", "transcribe")
    assert q.recover_orphans() == 1  # worker murió → vuelve a pending
    q.retry_later("s1", "boom", attempts=1, delay_s=3600)
    assert q.next_ready() is None  # en backoff
    q.reset("s1")
    q.done("s1")
    assert q.get("s1")["status"] == "done"


def test_config_defaults(tmp_path: Path):
    cfg = Config(paths=Paths(home=tmp_path))
    assert cfg.paths.sessions == tmp_path / "sessions"
    assert cfg.claude.model == "claude-opus-5-5"


def test_vad_map_exact():
    from recorder_worker.steps.transcribe import VadMap
    vm = VadMap([(6.98, 7.65), (7.94, 11.93), (20.35, 21.57)])
    assert vm.real(0.0) == 6.98
    assert abs(vm.real(0.87) - 7.94) < 1e-6  # 0.67 de voz + 0.2 de solape → 2º intervalo
    assert abs(vm.real(5.06) - 20.35) < 1e-6  # 3er intervalo
    assert abs(vm.real(5.2) - 20.49) < 1e-6
    assert abs(vm.real(4.95, snap_forward_s=0.25) - 20.35) < 1e-6
    # palabra cuyo inicio cae en el intervalo previo pero termina en el siguiente
    assert abs(vm.real_start(4.70, 5.30) - 20.35) < 1e-6
    # palabra que termina justo antes del siguiente intervalo → pertenece a él
    assert abs(vm.real_start(4.70, 4.85) - 20.35) < 1e-6
    # palabra normal dentro de un intervalo
    assert abs(vm.real_start(1.0, 1.5) - 8.07) < 1e-6


def test_provider_json_parsing():
    from recorder_worker.providers import _parse
    raw = ('<think>pensando…</think>Aquí va: {"titulo_sugerido":"T","resumen_ejecutivo":"R",'
           '"participantes_mencionados":[],"temas":[],"decisiones":["D"],"action_items":[],'
           '"preguntas_abiertas":[],"riesgos":[]}')
    assert _parse(raw).decisiones == ["D"]


def test_audio_echo_detection():
    """El eco sigue la envolvente del sistema con retraso; la voz propia no."""
    import numpy as np
    from recorder_worker.steps.echo import TrackEnvelope, echo_score

    rng = np.random.default_rng(0)
    n = 500  # 10 s en tramas de 20 ms
    system = np.where(rng.random(n) > 0.4, -20 + 8 * rng.standard_normal(n), -70).astype(np.float32)
    echo = np.concatenate([np.full(5, -80), system[:-5] - 18]).astype(np.float32)  # 100 ms tarde, más bajo
    own = np.where(rng.random(n) > 0.5, -25 + 6 * rng.standard_normal(n), -75).astype(np.float32)
    sys_e = TrackEnvelope([(0.0, system)])
    assert echo_score(TrackEnvelope([(0.0, echo)]), sys_e, 1.0, 8.0) > 0.9
    assert echo_score(TrackEnvelope([(0.0, own)]), sys_e, 1.0, 8.0) < 0.3
    # sistema en silencio: nunca es eco
    quiet = TrackEnvelope([(0.0, np.full(n, -100, np.float32))])
    assert echo_score(TrackEnvelope([(0.0, own)]), quiet, 1.0, 8.0) == 0.0


def test_speakers_chunk_without_voiceprints(tmp_path: Path):
    """Un bloque sin frases largas (silencio, sólo "Sí.") no debe romper la sesión."""
    import json
    import wave

    import numpy as np
    import pytest

    from recorder_worker.config import load_config
    from recorder_worker.session import Session
    from recorder_worker.steps.speakers import assign_speakers, embed_track, enabled

    cfg = load_config()
    if not enabled(cfg):
        pytest.skip("modelo de voces no instalado")
    (tmp_path / "work").mkdir()
    (tmp_path / "manifest.json").write_text(json.dumps({"id": "t", "tracks": {}}))
    s = Session(tmp_path)
    with wave.open(str(s.wav16k("system.000")), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(np.zeros(16000 * 3, dtype=np.int16).tobytes())
    segs = [{"start": 0.5, "end": 0.9, "text": "Sí."}]
    s.segments("system.000").write_text(json.dumps({"segments": segs}))
    embed_track(cfg, s, "system.000")
    data = np.load(s.work / "system.000.emb.npz")
    assert len(data["idx"]) == 0
    assert assign_speakers(cfg, s, {"system.000": segs}) == 0


def test_cut_points_auto_language():
    from recorder_worker.steps.transcribe import cut_points

    # corto: no se corta
    assert cut_points([(0, 100)], 200, target_s=180) == []
    # corta en mitad del primer silencio a partir de ~180 s
    iv = [(0, 170), (175, 190), (194, 400), (402, 600)]
    assert cut_points(iv, 600, target_s=180) == [192.0, 401.0]
    # sin silencios: corte fijo
    assert cut_points([(0, 600)], 600, target_s=180) == [180, 360]
    assert cut_points([], 600, target_s=180) == [180, 360]


def test_glossary_prompt_language(tmp_path):
    from recorder_worker.config import load_config
    from recorder_worker.steps.transcribe import glossary_prompt

    cfg = load_config()
    g = tmp_path / "g.txt"
    g.write_text("Laura\nOKR\n", encoding="utf-8")
    cfg.whisper.glossary_file = g
    assert glossary_prompt(cfg, "es") == "Glosario: Laura, OKR."
    assert glossary_prompt(cfg, "auto") == "Laura, OKR."


def test_split_by_turns_cuts_at_speaker_change_and_marks_overlap():
    from recorder_worker.steps.speakers import rejoin, split_by_turns

    words = [[0.0, 0.4, "Creo"], [0.4, 0.8, "que"], [0.8, 1.2, "sí."], [1.3, 1.7, "Pues"],
             [1.7, 2.1, "yo"], [2.1, 2.5, "no"], [2.5, 2.9, "estoy"], [2.9, 3.3, "seguro."]]
    seg = {"start": 0.0, "end": 3.3, "text": "Creo que sí. Pues yo no estoy seguro.", "words": words}
    turns = [(0.0, 1.25, 0), (1.25, 3.4, 1), (2.0, 3.4, 0)]  # al final hablan los dos
    out = split_by_turns([seg], turns)
    assert [x["text"] for x in out] == ["Creo que sí.", "Pues yo no estoy seguro."]
    assert out[1].get("overlap") and not out[0].get("overlap")
    assert all("words" not in x for x in out)
    # si al final resultan ser la misma voz, la frase vuelve a quedar entera
    for x in out:
        x["speaker"] = "Persona 1"
    assert [x["text"] for x in rejoin(out)] == ["Creo que sí. Pues yo no estoy seguro."]


def test_split_by_turns_ignores_tiny_fragments():
    from recorder_worker.steps.speakers import split_by_turns

    words = [[0.0, 0.3, "Vale,"], [0.3, 0.7, "lo"], [0.7, 1.1, "reviso"], [1.1, 1.5, "mañana."]]
    seg = {"start": 0.0, "end": 1.5, "text": "Vale, lo reviso mañana.", "words": words}
    out = split_by_turns([seg], [(0.0, 0.25, 0), (0.25, 1.6, 1)])
    assert [x["text"] for x in out] == ["Vale, lo reviso mañana."]


def test_nombres_de_voz_no_pasan_a_otras_reuniones(tmp_path):
    """La misma voz exacta, ya con nombre en otra reunión, sigue siendo "Persona N" aquí."""
    import json

    import numpy as np

    from recorder_worker.session import Session
    from recorder_worker.steps.speakers import assign_speakers

    cfg = Config(paths=Paths(home=tmp_path))
    cfg.speakers.enabled = True
    cfg.speakers.model = tmp_path / "m.onnx"
    cfg.speakers.model.write_bytes(b"x")
    a, b = np.eye(192)[0], np.eye(192)[1]
    old = cfg.paths.sessions / "vieja"
    (old / "work").mkdir(parents=True)
    (old / "work" / "voices.json").write_text(json.dumps({"Persona 1": a.tolist(), "Stephanie": b.tolist()}))
    manifest = json.dumps({"speaker_names": {"Persona 1": "Laura"}})
    (old / "manifest.json").write_text(manifest)
    new = cfg.paths.sessions / "nueva"
    (new / "work").mkdir(parents=True)
    (new / "manifest.json").write_text("{}")
    np.savez(new / "work" / "system.000.emb.npz", idx=np.arange(4), emb=np.stack([a, b, a, b]).astype(np.float32))
    segs = [{"start": i * 5.0, "end": i * 5.0 + 4, "text": "hola"} for i in range(4)]
    assert assign_speakers(cfg, Session(new), {"system.000": segs}) == 2
    assert [x["speaker"] for x in segs] == ["Persona 1", "Persona 2", "Persona 1", "Persona 2"]
    assert set(json.loads((new / "work" / "voices.json").read_text())) == {"Persona 1", "Persona 2"}
    assert (old / "manifest.json").read_text() == manifest


def test_pick_model_by_quality(tmp_path):
    import pytest

    from recorder_worker.config import load_config
    from recorder_worker.steps.transcribe import pick_model
    from recorder_worker.util import PermanentError

    cfg = load_config()
    cfg.whisper.model, cfg.whisper.fast_model = tmp_path / "large.bin", tmp_path / "turbo.bin"
    with pytest.raises(PermanentError):
        pick_model(cfg, "max")
    cfg.whisper.fast_model.write_bytes(b"x")          # sólo el rápido: se usa siempre
    assert pick_model(cfg, "max") == cfg.whisper.fast_model
    cfg.whisper.model.write_bytes(b"x")               # los dos: según la calidad
    assert pick_model(cfg, "max") == cfg.whisper.model
    assert pick_model(cfg, "fast") == cfg.whisper.fast_model


def test_parse_whisper_json_letra_partida_entre_tokens(tmp_path):
    """whisper -ojf puede partir «é» (C3 A9) entre dos tokens: JSON no UTF-8."""
    from recorder_worker.steps.transcribe import parse_whisper_json

    def tok(text: bytes, a: int, b: int) -> bytes:
        return (b'{"text": "' + text + b'", "offsets": {"from": %d, "to": %d}}' % (a, b))

    toks = b",".join([tok(b" Fue", 0, 300), tok(b" un", 300, 500), tok(b" \xc3", 500, 600),
                      tok(b"\xa9xito.", 600, 900)])
    raw = (b'{"transcription": [{"offsets": {"from": 0, "to": 900}, "text": " Fue un \xc3\xa9xito.", '
           b'"tokens": [' + toks + b']}]}')
    f = tmp_path / "p.json"
    f.write_bytes(raw)
    segs = parse_whisper_json(f)
    assert segs[0]["text"] == "Fue un éxito."
    assert [w[2] for w in segs[0]["words"]] == ["Fue", "un", "éxito."]


def test_turn_cuts_corta_al_cambiar_de_voz():
    from recorder_worker.steps.transcribe import turn_cuts

    turns = [(0.0, 5.0, 0), (5.6, 9.0, 1), (9.0, 12.0, 1), (12.6, 12.9, 0), (13.0, 20.0, 2)]
    # 0→1 en mitad del silencio; 1 sigue; 1→0 a 12.3; 0→2 sin pausa real (0,1 s): no se corta
    assert turn_cuts(turns, 20.0) == [5.3, 12.3]
    # cambio de voz sin pausa o pisándose: suele ser error de pyannote a mitad de frase
    assert turn_cuts([(0.0, 6.0, 0), (5.0, 9.0, 1)], 9.0) == []
    assert turn_cuts([(0.0, 4.4, 3), (4.4, 6.0, 5)], 6.0) == []
    assert turn_cuts([], 10.0) == []


def test_silence_cuts_y_audio_ctx():
    from recorder_worker.steps.transcribe import audio_ctx_for, silence_cuts

    assert silence_cuts([(0.0, 3.0), (3.5, 6.0), (9.0, 10.0)]) == [7.5]
    assert audio_ctx_for(5.0) == 512      # 7 s ≤ 10,24 s
    assert audio_ctx_for(12.0) == 768     # 14 s ≤ 15,36 s
    assert audio_ctx_for(23.5) == 0       # nunca menos que el trozo: completo
    assert audio_ctx_for(5.0, floor=1024) == 1024  # turbo: con 512 repite texto


def test_write_pieces_exactos(tmp_path):
    import wave
    from recorder_worker.steps.transcribe import _write_pieces

    src = tmp_path / "a.wav"
    with wave.open(str(src), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(bytes(range(256)) * 250)  # 32000 bytes = 16000 muestras = 1 s
    pieces = _write_pieces(src, tmp_path, [0.0, 0.25, 1.0])
    with wave.open(str(pieces[0])) as a, wave.open(str(pieces[1])) as b:
        assert (a.getnframes(), b.getnframes()) == (4000, 12000)


def test_cli_para_agentes(tmp_path: Path, capsys):
    """list/show/search: salida estable para agentes, sin tocar las sesiones."""
    import argparse
    import json

    from recorder_worker import cli
    from recorder_worker.config import Config, Paths
    from recorder_worker.queue import Queue

    cfg = Config(paths=Paths(home=tmp_path / "home"))
    cfg.paths.ensure()
    for sid, txt in (("2026-11-01_0900_a_aa11", "[00:00:01] Ana: hola presupuesto\n"), ("2026-11-02_0900_b_bb22", None)):
        d = cfg.paths.sessions / sid
        d.mkdir()
        (d / "manifest.json").write_text(json.dumps({"id": sid, "title": sid[-4:], "pipeline": "done" if txt else "processing"}))
        if txt:
            (d / "transcript.txt").write_text(txt)
    q = Queue(cfg.paths.db)

    cli.cmd_list(cfg, q, argparse.Namespace(limit=10, json=True))
    rows = json.loads(capsys.readouterr().out)
    assert [r["id"][-4:] for r in rows] == ["bb22", "aa11"]  # más reciente primero
    assert rows[1]["transcript_txt"].endswith("transcript.txt") and rows[0]["transcript_txt"] is None

    cli.cmd_show(cfg, q, argparse.Namespace(session="aa11", format="txt"))
    assert "presupuesto" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.cmd_show(cfg, q, argparse.Namespace(session="bb22", format="txt"))

    cli.cmd_search(cfg, q, argparse.Namespace(text="PRESUPUESTO", limit=10, json=True))
    hits = json.loads(capsys.readouterr().out)
    assert hits == [{"id": "2026-11-01_0900_a_aa11", "title": "aa11", "line": 1, "text": "[00:00:01] Ana: hola presupuesto"}]


def test_ia_por_defecto_ninguna_y_ai_json(tmp_path: Path, monkeypatch):
    """Sin IA elegida no se envía nada; la app manda con ai.json."""
    import json

    from recorder_worker import providers
    from recorder_worker.config import apply_ai_settings
    from recorder_worker.util import PermanentError

    cfg = Config(paths=Paths(home=tmp_path))
    assert cfg.summary.provider == "none"
    with pytest.raises(PermanentError, match="ninguna IA"):
        providers.generate(cfg, "none", "s", "u")

    (tmp_path / "ai.json").write_text(json.dumps({
        "provider": "openai", "auto": True, "template": "comercial",
        "openai_base_url": "https://api.groq.com/openai/v1", "openai_model": "m1", "local_model": ""}))
    apply_ai_settings(cfg)
    assert (cfg.summary.provider, cfg.summary.auto, cfg.summary.template) == ("openai", True, "comercial")
    assert (cfg.openai.base_url, cfg.openai.model) == ("https://api.groq.com/openai/v1", "m1")
    assert cfg.local.model  # un valor vacío no borra el de por defecto

    monkeypatch.setattr(providers, "api_key", lambda p: None)
    with pytest.raises(PermanentError, match="No hay clave"):
        providers.generate(cfg, "openai", "s", "u")


def test_compatible_openai_sin_response_format(monkeypatch):
    """Si el modelo rechaza response_format, se repite sin él."""
    from recorder_worker import providers
    from recorder_worker.config import Config
    from recorder_worker.util import PermanentError

    cfg = Config()
    cfg.openai.base_url, cfg.openai.model = "https://x/v1", "m"
    monkeypatch.setattr(providers, "api_key", lambda p: "k")
    bodies = []
    ok = '{"titulo_sugerido":"t","resumen_ejecutivo":"r","participantes_mencionados":[],"temas":[],"decisiones":["d"],"action_items":[],"preguntas_abiertas":[],"riesgos":[]}'

    def fake_chat(url, headers, body, timeout, check_length=True):
        bodies.append(body)
        if "response_format" in body:
            raise PermanentError("petición rechazada (400): response_format no soportado")
        return ok

    monkeypatch.setattr(providers, "_chat", fake_chat)
    r = providers.generate(cfg, "openai", "sistema", "texto")
    assert r.decisiones == ["d"] and len(bodies) == 2 and "response_format" not in bodies[1]


def test_save_summary_de_agente(tmp_path: Path, capsys):
    import argparse
    import io
    import json
    import sys as _sys

    from recorder_worker import cli
    from recorder_worker.queue import Queue

    cfg = Config(paths=Paths(home=tmp_path / "home"))
    cfg.paths.ensure()
    d = cfg.paths.sessions / "2026-11-03_0900_c_cc33"
    d.mkdir()
    (d / "manifest.json").write_text(json.dumps({"id": d.name, "title": "Reunión"}))
    q = Queue(cfg.paths.db)
    payload = {"titulo_sugerido": "Plan Q1", "resumen_ejecutivo": "Se acordó el plan.", "participantes_mencionados": ["Ana"],
               "temas": [], "decisiones": ["Lanzar en enero"], "action_items": [], "preguntas_abiertas": [], "riesgos": []}
    old = _sys.stdin
    try:
        _sys.stdin = io.StringIO(json.dumps(payload))
        cli.cmd_save_summary(cfg, q, argparse.Namespace(session="cc33", file=None, by="Claude Code"))
        md = (d / "summary.md").read_text()
        assert "Lanzar en enero" in md and "Claude Code" in md
        m = json.loads((d / "manifest.json").read_text())
        assert m["summary_status"] == "done" and m["summary_provider"] == "Claude Code" and m["suggested_title"] == "Plan Q1"

        _sys.stdin = io.StringIO("## Resumen\n\nTexto libre.")
        cli.cmd_save_summary(cfg, q, argparse.Namespace(session="cc33", file=None, by=None))
        assert (d / "summary.md").read_text().startswith("## Resumen") and not (d / "summary.json").exists()

        _sys.stdin = io.StringIO('{"titulo_sugerido": 1}')
        with pytest.raises(SystemExit):
            cli.cmd_save_summary(cfg, q, argparse.Namespace(session="cc33", file=None, by=None))
    finally:
        _sys.stdin = old


def test_suscripcion_via_codex(tmp_path: Path, monkeypatch):
    """Proveedor «tu suscripción»: llama a codex exec con el esquema estricto y lee su salida."""
    import json
    import stat

    from recorder_worker import providers
    from recorder_worker.config import Config

    schema = providers.strict_schema({"type": "object", "title": "X", "properties": {"a": {"type": "string", "title": "A"}}})
    assert schema == {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": False, "required": ["a"]}

    fake = tmp_path / "codex"
    fake.write_text('#!/bin/sh\n'
                    'while [ $# -gt 0 ]; do case "$1" in -o) OUT="$2"; shift;; --output-schema) SCH="$2"; shift;; esac; shift; done\n'
                    'cat > /dev/null\n'
                    'test -s "$SCH" || exit 3\n'
                    'printf \'%s\' \'{"titulo_sugerido":"t","resumen_ejecutivo":"r","participantes_mencionados":[],"temas":[],'
                    '"decisiones":["ok"],"action_items":[],"preguntas_abiertas":[],"riesgos":[]}\' > "$OUT"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(providers, "find_cli", lambda tool: str(fake))
    cfg = Config()
    cfg.cli.tool = "codex"
    r = providers.generate(cfg, "cli", "sistema", "transcripción")
    assert r.decisiones == ["ok"]
    assert "tu suscripción" in providers.describe(cfg, "cli")
    assert json.dumps(schema)


import json  # noqa: E402

from recorder_worker.session import Session  # noqa: E402


def _done_session(root: Path, sid: str, **extra) -> Session:
    d = root / sid
    (d / "chunks").mkdir(parents=True)
    (d / "work" / "system.000.pieces").mkdir(parents=True)
    (d / "chunks" / "mic_000.caf").write_bytes(b"x" * 1000)
    (d / "chunks" / "system_000.caf").write_bytes(b"x" * 1000)
    (d / "work" / "mic.000.16k.wav").write_bytes(b"x" * 300)
    (d / "work" / "mic.000.env.npy").write_bytes(b"x" * 10)
    (d / "work" / "system.000.pieces" / "p0.wav").write_bytes(b"x" * 50)
    for keep in ("mic.000.segments.json", "voices.json", "system.000.emb.npz", "validate.json"):
        (d / "work" / keep).write_text("{}")
    for keep in ("transcript.json", "transcript.md", "playback.m4a", "playback.json"):
        (d / keep).write_text("{}")
    m = {"id": sid, "status": "recorded", "pipeline": "done",
         "tracks": {"mic.000": {"file": "chunks/mic_000.caf", "first_host_time_s": 0},
                    "system.000": {"file": "chunks/system_000.caf", "first_host_time_s": 0}}}
    m.update(extra)
    (d / "manifest.json").write_text(json.dumps(m))
    return Session(d)


def test_storage_borra_audio_y_conserva_lo_util(tmp_path: Path):
    from recorder_worker import storage
    cfg = Config(paths=Paths(home=tmp_path))
    s = _done_session(cfg.paths.sessions, "a")
    assert storage.keep_policy(cfg) == "delete"
    assert storage.reclaimable(cfg) == {"policy": "delete", "sessions": 1, "bytes": 2360}
    storage.after_done(cfg, s)
    assert not (s.path / "chunks").exists()
    assert not list(s.work.glob("*.16k.wav")) and not list(s.work.glob("*.pieces"))
    for keep in ("transcript.json", "playback.m4a", "work/voices.json", "work/mic.000.segments.json",
                 "work/system.000.emb.npz"):
        assert (s.path / keep).is_file(), keep
    m = s.manifest()
    assert m["audio_purged"] and m["audio_freed_bytes"] == 2360
    assert storage.purge(s) == 0  # idempotente


def test_storage_7_dias_y_sesiones_antiguas(tmp_path: Path):
    from recorder_worker import storage
    cfg = Config(paths=Paths(home=tmp_path))
    storage.storage_path(cfg).write_text(json.dumps({"keep_audio": "7d"}))
    s = _done_session(cfg.paths.sessions, "nueva")
    old = _done_session(cfg.paths.sessions, "antigua")  # sin plazo: no se toca sola
    rec = _done_session(cfg.paths.sessions, "grabando", status="recording")
    storage.after_done(cfg, s)
    exp = s.manifest()["audio_expires_at"]
    assert storage.sweep(cfg, now=exp - 1) == 0 and (s.path / "chunks").is_dir()
    assert storage.sweep(cfg, now=exp + 1) == 1 and not (s.path / "chunks").exists()
    assert (old.path / "chunks").is_dir()
    assert storage.purge_all(cfg)["sessions"] == 1  # sólo la antigua; la que graba, nunca
    assert (rec.path / "chunks").is_dir()


def test_storage_siempre_no_borra(tmp_path: Path):
    from recorder_worker import storage
    cfg = Config(paths=Paths(home=tmp_path))
    storage.storage_path(cfg).write_text(json.dumps({"keep_audio": "always"}))
    s = _done_session(cfg.paths.sessions, "a")
    storage.after_done(cfg, s)
    assert (s.path / "chunks").is_dir() and not s.manifest().get("audio_expires_at")


def test_storage_retranscribir_sin_original(tmp_path: Path):
    from recorder_worker import storage
    from recorder_worker.pipeline import AUDIO_STEPS
    cfg = Config(paths=Paths(home=tmp_path))
    s = _done_session(cfg.paths.sessions, "a")
    storage.purge(s)
    storage.restore_from_playback(s)
    m = s.manifest()
    assert m["tracks"] == {"mixed": {"file": "audio.m4a", "first_host_time_s": 0.0}}
    assert not m["audio_purged"] and (s.path / "audio.m4a").is_file()
    assert "transcribe" in AUDIO_STEPS


def test_alucinaciones_por_creditos_y_palabras_estiradas():
    assert is_hallucination("Transcription by CastingWords")
    assert is_hallucination("Thank you. Transcription by CastingWords Thank you.")
    assert is_hallucination("Thank you.", words=[[0.0, 24.6, "Thank"], [24.6, 30.0, "you."]])
    assert is_hallucination("Thank you.", dur=30.0)
    # Un "Thank you" real dura menos de un segundo.
    assert not is_hallucination("Thank you.", words=[[0.0, 0.3, "Thank"], [0.3, 0.6, "you."]])
    assert not is_hallucination("Thank you.", dur=1.1)
    assert not is_hallucination("Okay, got it. Thank you.", dur=5.2)
    # Frase larga con una palabra larga (pausa a mitad): no se toca.
    long = [[0, 0.3, "a"], [0.3, 5, "b"], [5, 5.3, "c"], [5.3, 5.6, "d"], [5.6, 6, "e"]]
    assert not is_hallucination("a b c d e", words=long)
