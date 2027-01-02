"""Comprehensive tests for A.U.R.A.'s upgraded research intelligence, parallel
tasking, source verification, document generation, and butler intent routing.

All network/model calls are mocked so the suite runs fast and deterministically
without spending Gemini API quota.
"""
from __future__ import annotations

import json
import threading
import time
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from core import gemini
from core.orchestration.task_planner import is_multi_task_candidate
from core.tasks import brain, document, intent, research, sources, web
from core.tasks.agents import AgentProfile
from core.tasks.engine import TaskEngine


# ── 1. core.gemini.parse_json ────────────────────────────────────────────────

class TestParseJson:
    def test_parses_fenced_and_trailing_braces(self):
        raw = (
            "<think>reasoning with {fake: true}</think>\n"
            "Here is the plan:\n```json\n{\"goal\": \"quantum\", \"n\": 3}\n```\n"
            "Note: formatting uses {braces}."
        )
        assert gemini.parse_json(raw) == {"goal": "quantum", "n": 3}

    def test_parses_embedded_array_and_rejects_garbage(self):
        assert gemini.parse_json("prefix [1, 2, 3] suffix") == [1, 2, 3]
        assert gemini.parse_json("not json at all", default="fallback") == "fallback"
        assert gemini.parse_json("", default=None) is None

    def test_research_parse_json_imports_cleanly(self):
        assert research.parse_json('{"ok": true}') == {"ok": True}
        assert research.parse_json('[1, 2]') is None


# ── 2. Source quality, deduplication, and citation formatting ────────────────

class TestSources:
    def test_url_dedup_strips_tracking_and_fragment(self):
        u1 = "https://www.nature.com/articles/s41586-024-001?utm_source=x&fbclid=abc#section2"
        u2 = "https://nature.com/articles/s41586-024-001/"
        assert sources.url_key(u1) == sources.url_key(u2)

    def test_reliability_scoring_ranks_primary_above_community(self):
        primary = sources.build_source_entry(
            1,
            "https://arxiv.org/abs/2401.00001",
            title="Quantum Error Correction Study",
            read=True,
            metadata={"authors": ["Alice Smith"], "publication_date": "2025-05-10", "doi": "10.1000/test"},
        )
        community = sources.build_source_entry(
            2,
            "https://www.reddit.com/r/quantum/comments/abc",
            title="Random thread",
            read=False,
        )
        assert primary["reliability_score"] > community["reliability_score"]
        assert primary["reliability_tier"] == "high"
        assert primary["source_type"] == "primary_research"
        assert community["reliability_tier"] == "low"
        assert community["source_type"] == "community"

    def test_deduplicate_and_independent_domains(self):
        e1 = sources.build_source_entry(1, "https://www.nist.gov/page?utm_source=a", title="NIST", read=True)
        e2 = sources.build_source_entry(2, "https://nist.gov/page/", title="NIST dup", read=True)
        e3 = sources.build_source_entry(3, "https://arxiv.org/abs/2501.0001", title="arXiv", read=True)
        uniq = sources.deduplicate_sources({"a": e1, "b": e2, "c": e3})
        assert len(uniq) == 2
        assert sources.independent_domains(uniq) == {"nist.gov", "arxiv.org"}

    @pytest.mark.parametrize("style", ["apa", "ieee", "mla", "chicago", "numbered"])
    def test_citation_styles_preserve_real_metadata_only(self, style):
        full = sources.build_source_entry(
            1,
            "https://ieee.org/paper/123",
            title="Solid-State Battery Architectures",
            read=True,
            metadata={
                "authors": ["Ada Lovelace", "Alan Turing"],
                "site_name": "IEEE Spectrum",
                "publication_date": "2025-03-14",
                "doi": "10.1109/TEST.2025.1",
            },
        )
        line = sources.format_reference(1, full, style=style)
        assert "Solid-State Battery Architectures" in line
        assert "2025" in line

        # Missing metadata: must NOT invent authors or DOIs
        sparse = sources.build_source_entry(2, "https://example.org/note", title="Sparse Note", read=False)
        sline = sources.format_reference(2, sparse, style=style)
        assert "doi:" not in sline.lower()
        assert "https://doi.org/" not in sline.lower()
        assert "snippet only" in sline.lower()
        if style == "apa":
            assert "(n.d.)" in sline


# ── 3. Web fetching SSRF & metadata extraction ───────────────────────────────

class TestWeb:
    def test_refuses_private_and_non_http_urls(self):
        with pytest.raises(web.Refused):
            web.check_url("file:///etc/passwd")
        with pytest.raises(web.Refused):
            web.check_url("http://127.0.0.1:8080/admin")
        with pytest.raises(web.Refused):
            web.check_url("http://192.168.1.1/")

    def test_extracts_html_metadata_and_body(self):
        html = b"""
        <html><head>
          <title>Superconducting Qubits Overview</title>
          <link rel="canonical" href="https://example.edu/qubits">
          <meta name="author" content="Dr. Grace Hopper">
          <meta property="article:published_time" content="2025-08-20T12:00:00Z">
          <meta property="og:site_name" content="Example University">
          <meta name="citation_doi" content="10.1234/qubits.2025">
        </head><body>
          <nav>Ignore menu</nav>
          <article>
            <h1>Superconducting Qubits</h1>
            <p>Transmon qubits reduce charge noise through a large Josephson-to-charging energy ratio.</p>
          </article>
        </body></html>
        """
        title, body, canonical, meta = web._text_from_html(html, "utf-8", "https://example.edu/qubits?utm_source=x")
        assert title == "Superconducting Qubits Overview"
        assert "Transmon qubits" in body
        assert "Ignore menu" not in body
        assert canonical == "https://example.edu/qubits"
        assert meta["authors"] == ["Dr. Grace Hopper"]
        assert meta["publication_date"] == "2025-08-20"
        assert meta["site_name"] == "Example University"
        assert meta["doi"] == "10.1234/qubits.2025"


# ── 4. Priority AI scheduler & error cooldowns ───────────────────────────────

class TestBrainScheduler:
    def test_cooldowns_and_error_classification(self):
        sched = brain._AIRequestScheduler(max_total=2, max_background=1, min_background_gap_s=0.0)
        sched.cool("gemini-fake", 60.0, "quota")
        assert sched.cooling_reason("gemini-fake") == "quota"
        snap = sched.snapshot()
        assert "gemini-fake" in snap["cooling_models"]
        sched.reset_cooldowns()
        assert sched.cooling_reason("gemini-fake") == ""

        assert brain._classify_error(RuntimeError("429 RESOURCE_EXHAUSTED")) == "quota"
        assert brain._classify_error(RuntimeError("404 model not found")) == "not_found"
        assert brain._classify_error(RuntimeError("API_KEY_INVALID")) == "auth"
        assert brain._classify_error(RuntimeError("503 service unavailable")) == "transient"

    def test_cancellation_unblocks_waiting_request(self):
        sched = brain._AIRequestScheduler(max_total=1, max_background=1, min_background_gap_s=0.0)
        assert sched.acquire(priority=brain.PRIORITY_BACKGROUND, timeout=2.0)
        cancel_ev = threading.Event()
        result = {}

        def waiter():
            result["ok"] = sched.acquire(priority=brain.PRIORITY_BACKGROUND, timeout=5.0, cancel_event=cancel_ev)

        t = threading.Thread(target=waiter)
        t.start()
        time.sleep(0.05)
        cancel_ev.set()
        t.join(timeout=2.0)
        assert result["ok"] is False
        sched.release(priority=brain.PRIORITY_BACKGROUND, ok=True)

    def test_ask_stops_on_auth_error_without_retry_storm(self):
        calls = []

        def fake_gemini(model, system, turns, decls, timeout_ms=60_000):
            calls.append(model)
            raise RuntimeError("API_KEY_INVALID: bad key")

        brain.SCHEDULER.reset_cooldowns()
        with (
            patch.object(gemini, "api_key", return_value="fake-key"),
            patch.object(brain, "_candidate_models", return_value=["m1", "m2", "m3"]),
            patch.object(brain, "_ask_gemini", side_effect=fake_gemini),
        ):
            with pytest.raises(brain.NoModel) as exc:
                brain.ask("sys", [{"role": "user", "text": "hi"}], None, priority="high")
        assert exc.value.transient is False
        assert calls == ["m1"]  # stopped immediately, did not retry m2/m3

    def test_ask_cools_quota_model_and_falls_back(self):
        calls = []

        def fake_gemini(model, system, turns, decls, timeout_ms=60_000):
            calls.append(model)
            if model == "m-quota":
                raise RuntimeError("429 RESOURCE_EXHAUSTED")
            return {"text": "answered", "calls": [], "model": model}

        brain.SCHEDULER.reset_cooldowns()
        with (
            patch.object(gemini, "api_key", return_value="fake-key"),
            patch.object(brain, "_candidate_models", return_value=["m-quota", "m-ok"]),
            patch.object(brain, "_ask_gemini", side_effect=fake_gemini),
        ):
            reply = brain.ask("sys", [{"role": "user", "text": "hi"}], None, priority="high")
        assert reply["text"] == "answered"
        assert calls == ["m-quota", "m-ok"]
        assert brain.SCHEDULER.cooling_reason("m-quota") == "quota"
        brain.SCHEDULER.reset_cooldowns()


# ── 5. Document generation (DOCX, ODT, TXT, MD) & verification ───────────────

SAMPLE_MD = """## Abstract

This technical study analyses modern lithium-iron-phosphate (LFP) and nickel-manganese-cobalt (NMC) battery chemistries across energy density, thermal stability, cycle life, and cost.

## Background and Foundations

Lithium-ion batteries operate by shuttling Li+ ions between a layered or olivine cathode and a graphite anode during charge and discharge cycles. Cell energy density depends on specific capacity (mAh/g) multiplied by nominal cell voltage (V).

## Comparative Analysis

| Criterion | LFP | NMC |
| --- | --- | --- |
| Thermal Stability | High | Moderate |
| Specific Energy | 140-180 Wh/kg | 200-280 Wh/kg |
| Cycle Life | 3000+ cycles | 1000-2000 cycles |

## Challenges and Limitations

Supply chain constraints for cobalt and nickel affect NMC manufacturing costs, whereas LFP exhibits lower cold-temperature conductivity and lower gravimetric energy density.

## Conclusion

Selection between LFP and NMC involves context-dependent engineering trade-offs rather than a universal winner [1, 2].

## References

[1] U.S. Department of Energy (2025). Energy Storage Handbook. https://energy.gov/storage

[2] NIST (2025). Battery Safety Review. https://nist.gov/battery
"""


class TestDocumentGeneration:
    def test_docx_generation_and_verification(self, tmp_path):
        res = document.create_research_document(
            title="Energy Storage Comparison",
            subtitle="LFP vs NMC Technical Assessment",
            markdown_body=SAMPLE_MD,
            output_dir=tmp_path,
            task_id="t1",
            editor="word",
            metadata={"date": "2026-12-31", "doc_type": "comparative_study", "citation_style": "ieee"},
            expected_headings=["Abstract", "Comparative Analysis", "References"],
            min_words=80,
            open_editor=False,
        )
        assert res["ok"] is True
        assert res["format"] == "docx"
        out = Path(res["path"])
        assert out.is_file()
        text = document.read_document_text(out)
        assert "Energy Storage Comparison" in text
        assert "Thermal Stability" in text
        assert "NIST" in text

    def test_odt_generation_is_valid_odf_archive(self, tmp_path):
        res = document.create_research_document(
            title="Battery Chemistry Study",
            markdown_body=SAMPLE_MD,
            output_dir=tmp_path,
            task_id="t2",
            editor="libreoffice",
            metadata={"date": "2026-12-31", "doc_type": "technical_paper", "citation_style": "apa"},
            expected_headings=["Abstract", "Conclusion", "References"],
            min_words=80,
            open_editor=False,
        )
        assert res["ok"] is True
        assert res["format"] == "odt"
        out = Path(res["path"])
        with zipfile.ZipFile(str(out), "r") as zf:
            names = zf.namelist()
            assert names[0] == "mimetype"
            assert zf.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
            assert zf.read("mimetype").decode() == "application/vnd.oasis.opendocument.text"
            assert "META-INF/manifest.xml" in names
            assert "content.xml" in names
            assert "styles.xml" in names
        assert "Thermal Stability" in document.read_document_text(out)

    def test_txt_generation_for_notepad(self, tmp_path):
        res = document.create_research_document(
            title="Notepad Research Draft",
            markdown_body=SAMPLE_MD,
            output_dir=tmp_path,
            task_id="t3",
            editor="notepad",
            min_words=80,
            open_editor=False,
        )
        assert res["ok"] is True
        assert res["format"] == "txt"
        body = Path(res["path"]).read_text(encoding="utf-8")
        assert "NOTEPAD RESEARCH DRAFT" in body
        assert "1. ABSTRACT" in body
        assert "REFERENCES" in body

    def test_truncation_and_missing_refs_detected(self, tmp_path):
        short = tmp_path / "short.txt"
        short.write_text("Quantum computing uses qubits.", encoding="utf-8")
        ver = document.verify_document(short, require_references=True, min_words=100, draft_words=500)
        assert ver["ok"] is False
        assert ver["truncated"] is True
        assert ver["has_references"] is False

    def test_transmon_equation_and_rich_math_formatting_across_all_formats(self, tmp_path):
        from core.tasks import math_fmt

        raw_eq = r"\hat{H} = 4E_C(\hat{n} - n_g)^2 - E_J \cos\hat{\phi}"
        uni = math_fmt.latex_to_unicode(raw_eq)
        assert "\\" not in uni
        assert "$$" not in uni
        assert "cos" in uni
        assert "φ" in uni
        assert "²" in uni
        assert "−" in uni

        # Verify native Word OMML structure contains accents, subscripts, superscripts & upright cos
        omml = math_fmt.latex_to_omml_lxml(raw_eq, display=True)
        omml_xml = __import__("lxml.etree").etree.tostring(omml, encoding="unicode")
        assert "oMathPara" in omml_xml
        assert "accPr" in omml_xml
        assert "sSub" in omml_xml
        assert "sSup" in omml_xml
        assert "cos" in omml_xml
        assert r"\hat" not in omml_xml

        # Build a realistic formal math/physics document including embedded display math,
        # fractions, roots, currency guard, bold/italic/bold-italic, callout box, and "Where:" list.
        math_md = (
            "## Transmon Hamiltonian\n\n"
            "The **Cooper-pair box** with an elevated Josephson energy ratio costs roughly "
            "$50 and $100 per wafer test chip, while its *quantum state* obeys "
            r"$$\hat{H} = 4E_C(\hat{n} - n_g)^2 - E_J \cos\hat{\phi}$$"
            " where **charging energy** $E_C$ and *Josephson energy* $E_J$ satisfy $E_J / E_C \\gg 1$.\n\n"
            "**Where:**\n"
            "- $\\hat{H}$ — **Hamiltonian operator** (joules, J).\n"
            "- $E_C$ — single-electron **charging energy**.\n"
            "- $\\hat{n}$ — Cooper-pair number operator, paired with offset charge $n_g$.\n\n"
            "**Definition:** A ***transmon qubit*** suppresses charge dispersion exponentially "
            "as a function of $\\sqrt{8 E_J / E_C}$.\n\n"
            "The quadratic root formula is shown separately below:\n\n"
            r"$$x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a} \tag{2}$$"
            "\n\n"
            "## References\n\n"
            "[1] Koch et al. (2007). Charge-insensitive qubit design. https://arxiv.org/abs/cond-mat/0703002\n"
        )

        # Ensure embedded $$...$$ was split into its own separate display block
        blocks = document.parse_markdown(math_md)
        kinds = [b.kind for b in blocks]
        assert kinds.count("math") == 2
        assert "callout" in kinds

        # 1. DOCX — must contain real <m:oMathPara>, NO raw $$/\hat/\phi/\frac, preserve currency
        d_res = document.create_research_document(
            title="Transmon Qubit Notes",
            markdown_body=math_md,
            output_dir=tmp_path,
            task_id="math_docx",
            editor="word",
            min_words=50,
            open_editor=False,
        )
        assert d_res["ok"] is True
        docx_path = Path(d_res["path"])
        with zipfile.ZipFile(str(docx_path), "r") as zf:
            doc_xml = zf.read("word/document.xml").decode("utf-8")
        assert "<m:oMathPara>" in doc_xml
        assert "<m:f>" in doc_xml   # native fraction
        assert "<m:rad>" in doc_xml  # native square root
        assert "<m:acc>" in doc_xml  # native \hat accent
        assert "$$" not in doc_xml
        assert r"\hat" not in doc_xml
        assert r"\frac" not in doc_xml
        assert r"\cos" not in doc_xml
        assert "$50 and $100" in document.read_document_text(docx_path)
        assert "Definition" in document.read_document_text(docx_path)

        # 2. ODT — must preserve real bold/italic/sub/sup spans and separate Equation paragraph
        o_res = document.create_research_document(
            title="Transmon Qubit Notes",
            markdown_body=math_md,
            output_dir=tmp_path,
            task_id="math_odt",
            editor="libreoffice",
            min_words=50,
            open_editor=False,
        )
        assert o_res["ok"] is True
        with zipfile.ZipFile(str(o_res["path"]), "r") as zf:
            odt_xml = zf.read("content.xml").decode("utf-8")
            odt_styles = zf.read("styles.xml").decode("utf-8")
        assert 'text:style-name="Equation"' in odt_xml
        assert 'text:style-name="T_Bold"' in odt_xml
        assert 'text:style-name="T_Italic"' in odt_xml
        assert 'text:style-name="T_BoldItalic"' in odt_xml
        assert 'text:style-name="T_MathSub"' in odt_xml
        assert 'text:style-name="T_MathSup"' in odt_xml
        assert 'text:style-name="Callout"' in odt_xml
        assert 'style:text-position="sub 58%"' in odt_styles
        assert "$$" not in odt_xml
        assert r"\hat" not in odt_xml
        assert r"\frac" not in odt_xml

        # 3. TXT (Notepad) — separate centered line with equation numbers & Unicode math
        t_res = document.create_research_document(
            title="Transmon Qubit Notes",
            markdown_body=math_md,
            output_dir=tmp_path,
            task_id="math_txt",
            editor="notepad",
            min_words=50,
            open_editor=False,
        )
        assert t_res["ok"] is True
        txt = Path(t_res["path"]).read_text(encoding="utf-8")
        assert "$$" not in txt
        assert r"\hat" not in txt
        assert r"\cos" not in txt
        assert r"\frac" not in txt
        assert "(1)" in txt
        assert "(2)" in txt
        assert "[DEFINITION]" in txt
        assert "cos" in txt
        assert "φ" in txt
        assert "²" in txt
        assert "$50 and $100" in txt


# ── 6. Full 10-stage ResearchRunner pipeline + offline honesty ───────────────

class _FakeTools:
    def __init__(self, pages: dict[str, dict] | None = None):
        self.names = ["search_web", "fetch_page"]
        self.has_web = True
        self.on_page = None
        self._pages = pages or {}

    def declarations(self):
        return [{"name": "search_web"}, {"name": "fetch_page"}]

    def execute(self, name: str, args: dict) -> str:
        if name == "search_web":
            if not self._pages:
                return "status=failed action=search_web reason=\"offline\""
            return "\n".join(f"{i}. {d['title']} {u}" for i, (u, d) in enumerate(self._pages.items(), 1))
        if name == "fetch_page":
            url = args.get("url", "")
            doc = self._pages.get(url)
            if not doc:
                return "status=failed action=fetch_page reason=\"404\""
            if self.on_page:
                self.on_page(url, doc)
            return doc["text"]
        return "unsupported"


def _make_engine(tmp_path: Path, ask_fn, tools_factory=None) -> TaskEngine:
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir(exist_ok=True)
    (agents_dir / "researcher.md").write_text(
        "---\nname: researcher\ntitle: Researcher\ndescription: Deep research\n"
        "mode: research\ntools: search_web, fetch_page\nminutes: 10\nrounds: 60\n---\n"
        "Verify every claim against opened pages.\n",
        encoding="utf-8",
    )
    return TaskEngine(
        root=tmp_path / "tasks",
        reports_dir=tmp_path / "reports",
        agents_dirs=[agents_dir],
        ask_fn=ask_fn,
        tools_factory=tools_factory,
        max_parallel=2,
        tick=0.05,
        autostart=False,
    )


class TestResearchPipeline:
    def test_quote_support_exact_partial_missing(self):
        page = "Superconducting transmon qubits operate at roughly 15 millikelvin inside dilution refrigerators."
        assert research.quote_support("operate at roughly 15 millikelvin", page) == "exact"
        assert research.quote_support("this sentence does not appear anywhere", page) == "missing"

    def test_full_pipeline_produces_verified_docx_with_conflicts_and_citations(self, tmp_path):
        pages = {
            "https://arxiv.org/abs/2501.0001": {
                "url": "https://arxiv.org/abs/2501.0001",
                "canonical_url": "https://arxiv.org/abs/2501.0001",
                "title": "Fault-Tolerant Quantum Logic",
                "text": "Surface code error correction achieves logical error suppression below threshold at physical error rates under 1 percent.",
                "metadata": {"authors": ["E. Researcher"], "publication_date": "2025-02-01", "site_name": "arXiv", "doi": "10.48550/arXiv.2501.0001"},
            },
            "https://nist.gov/quantum-review": {
                "url": "https://nist.gov/quantum-review",
                "canonical_url": "https://nist.gov/quantum-review",
                "title": "NIST Quantum Computing Assessment",
                "text": "Scaling cryogenic wiring remains a major obstacle, and some analysts argue practical advantage may require millions of physical qubits.",
                "metadata": {"authors": ["NIST Staff"], "publication_date": "2025-04-10", "site_name": "NIST"},
            },
        }
        stage_seq = []

        def fake_ask(system: str, turns: list, decls):
            if "[PHASE: PLAN]" in system:
                stage_seq.append("PLAN")
                return {"text": json.dumps({
                    "title": "Quantum Computing Technical Research Paper",
                    "goal": "Analyse fault-tolerant quantum computing architectures and scaling challenges",
                    "report_language": "English",
                    "complete_answer": "Mechanisms, error correction, conflicting timelines, and limitations",
                    "outline": ["Abstract", "Background", "Error Correction", "Challenges", "Conclusion"],
                    "subquestions": [
                        {"q": "How does surface-code error correction work?", "queries": ["surface code threshold"]},
                    ],
                }), "calls": []}
            if "[PHASE: INVESTIGATE]" in system:
                stage_seq.append("INVESTIGATE")
                n_calls = sum(1 for t in turns if t.get("role") == "tool")
                if n_calls == 0:
                    return {"text": "", "calls": [
                        {"id": "c1", "name": "fetch_page", "args": {"url": "https://arxiv.org/abs/2501.0001"}},
                        {"id": "c2", "name": "fetch_page", "args": {"url": "https://nist.gov/quantum-review"}},
                    ]}
                if n_calls == 1:
                    return {"text": "", "calls": [
                        {"id": "c3", "name": "record_finding", "args": {
                            "claim": "Surface codes suppress logical errors below roughly 1% physical error rate.",
                            "source_url": "https://arxiv.org/abs/2501.0001",
                            "quote": "Surface code error correction achieves logical error suppression below threshold at physical error rates under 1 percent.",
                            "stance": "supports",
                        }},
                        {"id": "c4", "name": "record_finding", "args": {
                            "claim": "Practical quantum advantage may require millions of physical qubits due to wiring overhead.",
                            "source_url": "https://nist.gov/quantum-review",
                            "quote": "practical advantage may require millions of physical qubits",
                            "stance": "contradicts",
                        }},
                    ]}
                return {"text": "", "calls": [
                    {"id": "c5", "name": "subquestion_done", "args": {"summary": "Both suppression potential and scaling challenges verified.", "confidence": "high"}},
                ]}
            if "[PHASE: REVIEW]" in system:
                stage_seq.append("REVIEW")
                return {"text": json.dumps({"gaps": []}), "calls": []}
            if "[PHASE: SYNTHESISE]" in system:
                stage_seq.append("SYNTHESISE")
                return {"text": "- Theme 1: Error correction below threshold.\n- Disagreement: timelines and qubit counts.", "calls": []}
            if "[PHASE: DRAFT]" in system:
                stage_seq.append("DRAFT")
                return {"text": (
                    "## Abstract\n\nThis paper investigates fault-tolerant quantum computing and surface-code error correction, "
                    "drawing on peer-reviewed and government technical assessments [1, 2].\n\n"
                    "## Background\n\nQuantum processors encode information in qubits capable of superposition and entanglement. "
                    "Physical qubits suffer decoherence and gate errors, necessitating active error correction [1].\n\n"
                    "## Error Correction\n\nSurface codes suppress logical error rates once physical errors fall below threshold, "
                    "demonstrating a credible pathway toward scalable fault tolerance [1].\n\n"
                    "## Challenges and Disagreements\n\nWhile theoretical progress is strong, independent assessments highlight "
                    "cryogenic wiring constraints and warn that practical advantage may demand millions of physical qubits [2]. "
                    "This tension explains differing industry timelines.\n\n"
                    "## Conclusion\n\nRealising useful fault-tolerant quantum computers requires closing the gap between sub-threshold "
                    "error-correction demonstrations and large-scale hardware engineering [1, 2].\n"
                ), "calls": []}
            if "[PHASE: QUALITY_REVIEW]" in system:
                stage_seq.append("QUALITY_REVIEW")
                return {"text": json.dumps({"passed": True, "issues": []}), "calls": []}
            return {"text": "done", "calls": []}

        eng = _make_engine(tmp_path, fake_ask, tools_factory=lambda t, p: _FakeTools(pages))
        task = eng.start(
            "Prepare a technical research paper on quantum computing in Word using IEEE citations",
            agent="researcher",
            minutes=10,
            deliver="silent",
            extra={"research_options": {"open_editor": False}},
        )
        eng._flags[task["id"]] = {"cancel": False, "finish": False, "pause": False, "halt": False, "cancel_event": threading.Event()}
        eng._run(task["id"])

        final = eng.get(task["id"])
        assert final["status"] == "done"
        assert final["stage"] == "COMPLETED"
        assert Path(final["document"]).is_file()
        assert final["document"].endswith(".docx")
        doc_text = document.read_document_text(Path(final["document"]))
        assert "Fault-Tolerant Quantum Logic" in doc_text
        assert "doi: 10.48550/arXiv.2501.0001" in doc_text
        assert "Error Correction" in doc_text
        assert "PLAN" in stage_seq and "REVIEW" in stage_seq and "SYNTHESISE" in stage_seq and "QUALITY_REVIEW" in stage_seq

        findings = [json.loads(line) for line in (eng.store.workdir(task["id"]) / "findings.jsonl").read_text(encoding="utf-8").splitlines()]
        assert all(f["support"] == "exact" for f in findings)
        assert any(f["stance"] == "contradicts" for f in findings)

    def test_offline_research_never_fabricates_citations(self, tmp_path):
        def fake_ask(system: str, turns: list, decls):
            if "[PHASE: PLAN]" in system:
                return {"text": json.dumps({
                    "title": "Semiconductor Lithography Overview",
                    "goal": "Explain EUV lithography",
                    "report_language": "English",
                    "subquestions": [{"q": "How does EUV work?", "queries": ["euv lithography"]}],
                }), "calls": []}
            if "[PHASE: INVESTIGATE]" in system:
                return {"text": "", "calls": [
                    {"id": "d1", "name": "subquestion_done", "args": {"summary": "No live sources reachable.", "confidence": "low"}},
                ]}
            if "[PHASE: REVIEW]" in system:
                return {"text": json.dumps({"gaps": []}), "calls": []}
            if "[PHASE: DRAFT]" in system:
                return {"text": (
                    "## Overview\n\nExtreme ultraviolet (EUV) lithography uses 13.5 nm radiation generated from laser-produced "
                    "tin plasma to pattern nanoscale features onto silicon wafers through reflective Bragg mirrors.\n\n"
                    "## Technical Constraints\n\nBecause glass absorbs 13.5 nm light, the entire optical path requires "
                    "vacuum conditions and multilayer molybdenum-silicon mirrors.\n"
                ), "calls": []}
            if "[PHASE: QUALITY_REVIEW]" in system:
                return {"text": json.dumps({"passed": True, "issues": []}), "calls": []}
            return {"text": "", "calls": []}

        eng = _make_engine(tmp_path, fake_ask, tools_factory=lambda t, p: _FakeTools({}))
        task = eng.start("Write a detailed report on semiconductor EUV lithography", agent="researcher", minutes=8, deliver="silent")
        eng._flags[task["id"]] = {"cancel": False, "finish": False, "pause": False, "halt": False, "cancel_event": threading.Event()}
        eng._run(task["id"])

        final = eng.get(task["id"])
        assert final["status"] == "done"
        assert "No live web sources were retrieved" in final["result"]
        assert "http://" not in final["result"] and "https://" not in final["result"]


# ── 7. Parallel tasking, pause, resume, steer, cancel ────────────────────────

class TestParallelTasking:
    def test_pause_resume_steer_and_progress_summary(self, tmp_path):
        started_ev = threading.Event()
        release_ev = threading.Event()

        def fake_ask(system: str, turns: list, decls):
            started_ev.set()
            release_ev.wait(timeout=3.0)
            return {"text": "Completed independent task.", "calls": []}

        eng = _make_engine(tmp_path, fake_ask, tools_factory=lambda t, p: _FakeTools({}))
        research_task = eng.start("Research robotics history in detail", agent="researcher", minutes=10, deliver="silent")
        # Pause before dispatching
        assert eng.pause(research_task["id"]) is True
        paused = eng.get(research_task["id"])
        assert paused["status"] == "paused"
        assert paused["stage"] == "PAUSED"

        # Steer & inspect factual progress while paused
        assert eng.steer(research_task["id"], "Also include industrial manipulators.") is True
        prog = eng.progress_summary(research_task["id"])
        assert prog["status"] == "paused"
        assert prog["stage"] == "PAUSED"
        assert eng.resume(research_task["id"]) is True
        assert eng.get(research_task["id"])["status"] == "queued"

        # Cancel cleanly
        assert eng.cancel(research_task["id"]) is True
        assert eng.get(research_task["id"])["status"] == "cancelled"
        release_ev.set()


# ── 8. Butler intent routing & orchestration isolation ───────────────────────

class TestIntentRouting:
    def test_deep_research_requests_recognized_and_not_hijacked_by_orchestrator(self):
        prompts = [
            "Research quantum computing in detail.",
            "Prepare a research paper on the development of artificial intelligence.",
            "Investigate the environmental effects of electronic waste.",
            "Compare different energy-storage technologies.",
            "Prepare a detailed technical report on the working of electric vehicles in Word.",
        ]
        for p in prompts:
            assert intent.is_deep_research_request(p) is True, p
            assert is_multi_task_candidate(p) is False, p

    def test_control_commands_vs_independent_tasks(self):
        assert intent.classify_research_intent("How is the research going?", has_active_research=True)["intent"] == "status_research"
        assert intent.classify_research_intent("Pause the research", has_active_research=True)["intent"] == "pause_research"
        assert intent.classify_research_intent("Resume the research", has_active_research=True)["intent"] == "resume_research"
        assert intent.classify_research_intent("Stop the research", has_active_research=True)["intent"] == "cancel_research"
        assert intent.classify_research_intent("Add a section on solid-state batteries to my research", has_active_research=True)["intent"] == "steer_research"

        # Independent conversation / computer tasks MUST return None
        assert intent.classify_research_intent("Open Spotify", has_active_research=True) is None
        assert intent.classify_research_intent("What is the difference between a qubit and a classical bit?", has_active_research=True) is None
        assert intent.classify_research_intent("Stop the music", has_active_research=True) is None

    def test_background_tasks_tool_uses_shared_desktop_engine(self):
        from actions import background_tasks as bt
        from core.tasks import desktop
        assert bt._engine() is desktop.ensure()
