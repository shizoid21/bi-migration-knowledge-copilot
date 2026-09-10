"""Executable browser-state regressions using Node's built-in runtime only."""

from pathlib import Path
import shutil
import subprocess
import textwrap

import pytest


ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")


def run_node(source: str) -> None:
    if NODE is None:
        pytest.skip("Node.js is not installed; GitHub Actions runs this contract")
    result = subprocess.run(
        [NODE, "-e", textwrap.dedent(source)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_stream_requires_payload_and_terminal_done_event():
    run_node(
        r"""
        const assert = require("node:assert/strict");
        const api = require("./web/app.js");

        const metaOnly = api.createStreamState();
        api.recordStreamEvent(metaOnly, "meta", {confidence:"likely"});
        assert.throws(() => api.completedStreamPayload(metaOnly), /before done/);

        const truncated = api.createStreamState();
        api.recordStreamEvent(truncated, "meta", {confidence:"likely"});
        api.recordStreamEvent(truncated, "token", {text:"partial"});
        assert.throws(() => api.completedStreamPayload(truncated), /before done/);

        const empty = api.createStreamState();
        api.recordStreamEvent(empty, "meta", {confidence:"likely"});
        api.recordStreamEvent(empty, "done", {});
        assert.throws(() => api.completedStreamPayload(empty), /no answer/);

        const complete = api.createStreamState();
        const meta = {confidence:"likely"};
        api.recordStreamEvent(complete, "meta", meta);
        api.recordStreamEvent(complete, "token", {text:"grounded answer"});
        api.recordStreamEvent(complete, "done", {});
        assert.deepEqual(api.completedStreamPayload(complete), {
          kind:"answer", meta, answer:"grounded answer"
        });

        const fallback = api.createStreamState();
        const payload = {answer:"safe deterministic answer", confidence:"likely"};
        api.recordStreamEvent(fallback, "meta", {confidence:"likely"});
        api.recordStreamEvent(fallback, "fallback", payload);
        api.recordStreamEvent(fallback, "done", {});
        assert.deepEqual(api.completedStreamPayload(fallback), {kind:"fallback", payload});
        """
    )


def test_failed_requests_clear_stale_answer_and_modal_identity():
    run_node(
        r"""
        const assert = require("node:assert/strict");
        const elements = {};
        const ids = [
          "answerBody", "sources", "routing", "confBadge", "answerTitle",
          "answerCard", "versionBlock", "risksBlock", "clarifyBlock",
          "qaBlock", "warnBlock", "loading", "modal", "mId", "mBadge",
          "mTitle", "mTags", "mOrigin", "mBody"
        ];
        for (const id of ids) {
          const classes = new Set();
          elements[id] = {
            innerHTML:"old", textContent:"old", className:"old",
            classList:{
              add:(name) => classes.add(name),
              remove:(name) => classes.delete(name),
              contains:(name) => classes.has(name),
            }
          };
        }
        const api = require("./web/app.js");
        global.document = {getElementById:(id) => elements[id]};
        global.fetch = async () => { throw new Error("network down"); };

        api.showAskError("new failure");
        assert.equal(elements.confBadge.textContent, "");
        assert.equal(elements.confBadge.className, "badge hidden");
        assert.equal(elements.answerTitle.textContent, "Ошибка");
        assert.equal(elements.answerBody.innerHTML, "new failure");

        (async () => {
          await api.openCase("NEW-CASE");
          assert.equal(elements.mId.textContent, "NEW-CASE");
          assert.equal(elements.mBadge.textContent, "");
          assert.equal(elements.mTitle.textContent, "Запись недоступна");
          assert.equal(elements.mTags.innerHTML, "");
          assert.equal(elements.mOrigin.textContent, "");
          assert.match(elements.mBody.innerHTML, /network down/);
        })().catch((error) => { console.error(error); process.exitCode = 1; });
        """
    )


def test_english_readme_walkthrough_localizes_the_visible_evidence_contract():
    run_node(
        r"""
        const assert = require("node:assert/strict");
        global.window = {location:{search:"?demo=join&lang=en"}};
        const api = require("./web/app.js");
        const localized = api.localizeWalkthroughPayload({
          answer:"Russian placeholder",
          retrieval_rationale:"Russian placeholder",
          version_notes:[], risks:[], clarify:[], qa_checklist:[],
          sources:[{
            id:"DEMO-CASE-005", title:"Russian title", confidence:"likely",
            source_type:"synthetic_case", relation:"primary"
          }]
        });

        assert.match(localized.answer, /dimension-key uniqueness/);
        assert.match(localized.retrieval_rationale, /Sources are ranked/);
        assert.match(localized.sources[0].title, /validate grain before joining/);
        assert.equal(localized.version_notes.length, 1);
        assert.ok(localized.risks.length > 0);
        assert.ok(localized.clarify.length > 0);
        assert.ok(localized.qa_checklist.length >= 4);
        assert.doesNotMatch(JSON.stringify(localized), /Russian placeholder/);
        """
    )


def test_private_browser_capability_contract():
    if NODE is None:
        pytest.skip("Node.js is not installed; GitHub Actions runs this contract")
    result = subprocess.run(
        [NODE, "tests/browser_private_mode_contract.js"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert "private browser contract passed" in result.stdout
