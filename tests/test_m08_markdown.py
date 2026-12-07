from __future__ import annotations

import hashlib
import json
import re
import unittest

from vibecoder.markdown import bullets, render_plan
from vibecoder.multi_agent_plans import canonical_json
from vibecoder.task_naming import METADATA_MARKER, pull_request_body


class MarkdownRenderingTests(unittest.TestCase):
    def test_unicode_and_literal_escapes_remain_distinct(self):
        values=("áéíóú ñ ¿Qué? ¡Sí!","français","Straße","Ελληνικά","العربية","中文",
            "emoji 🧪 𐍈","n\u0303",r"literal \u00f1 \n \t \\ C:\Users\example")
        rendered=bullets(values)
        for value in values:self.assertIn(value,rendered)
        self.assertIn("- áéíóú ñ",rendered);self.assertIn(r"\u00f1",rendered)
        self.assertNotIn("\\u00e1",rendered);self.assertNotIn("\\u00f1",rendered.splitlines()[0])

    def test_multiline_markdown_code_links_tables_and_html_are_not_reinterpreted(self):
        value="Primera línea\n\n```python\nprint(r'\\u00f1')\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n[enlace](https://example.invalid)\n<!-- literal -->"
        rendered=bullets((value,))
        self.assertTrue(rendered.startswith("- Primera línea\n  \n  ```python"))
        for fragment in ("print(r'\\u00f1')","| a | b |","[enlace](https://example.invalid)","<!-- literal -->"):
            self.assertIn(fragment,rendered)

    def test_plan_renders_all_typed_structures_without_changing_canonical_value(self):
        data={"version":2,"objective":"Máquina de estados 🎮","description":"Descripción con `código`.",
            "architecture_decisions":["Separar entrada y renderizador","Conservar 日本語"],
            "agent_operations":[{"operation":"create","identifier":"game-engine","name":"Motor de videojuegos",
                "role":"Física, animación y colisiones","responsibilities":["Gestionar física","Bloque:\n```json\n{\"x\": 1}\n```"],
                "exclusions":[],"justification":"Especialización explícita"}],
            "tasks":[{"id":"engine","title":"Implementar máquina","description":"Trabajo legítimo",
                "agent":"game-engine","dependencies":[],"acceptance":["Muestra créditos y menú","Conserva literal \\u00f1"]}]}
        before=canonical_json(data);digest=hashlib.sha256(before.encode()).hexdigest()
        body=render_plan(data=data,revision=2,digest=digest,plan_id="plan-id",marker_prefix="<!-- vibecoder:plan:")
        self.assertEqual(canonical_json(data),before);self.assertEqual(hashlib.sha256(canonical_json(data).encode()).hexdigest(),digest)
        for fragment in ("Motor de videojuegos","Física, animación y colisiones","- Muestra créditos y menú",
                         "- Conserva literal \\u00f1","Ninguna.","<!-- vibecoder:plan:plan-id -->"):
            self.assertIn(fragment,body)
        self.assertNotIn('["Muestra',body);self.assertNotIn("\\u00e1",body)

    def test_pr_decodes_known_list_contract_but_preserves_literal_escape_and_metadata(self):
        criteria=["La máquina muestra créditos y menú",r"Documentar literalmente \u00f1 y C:\Users\example"]
        task={"project_id":"project","canonical_name":"owner/demo","issue_number":25,"plan_id":"cycle",
            "plan_number":1,"plan_revision_id":"plan","plan_revision":1,"plan_digest":"d"*64,"id":"task",
            "visible_number":4,"visible_ref":"issue25-t4","logical_id":"engine","agent_identifier":"main",
            "agent_id":"agent","agent_revision":1,"canonical_branch":"vibecoder/issue25-p1-t4","base_branch":"main",
            "description":"Implementar animación ñ","acceptance_json":json.dumps(criteria)}
        attempt={"base_sha":"b"*40,"id":"attempt","attempt_number":1}
        body=pull_request_body(task=task,dependencies=("issue25-t2",),attempt=attempt)
        self.assertIn("- La máquina muestra créditos y menú",body);self.assertIn(r"\u00f1",body)
        self.assertNotIn("\\u00e1",body);self.assertNotIn('["La m',body);self.assertIn(f"<!-- {METADATA_MARKER}:task -->",body)
        encoded=re.search(r"```json\n(.+?)\n```",body,re.DOTALL).group(1)
        metadata=json.loads(encoded);self.assertEqual(metadata["task_ref"],"issue25-t4");self.assertEqual(metadata["dependencies"],["issue25-t2"])
        self.assertEqual(json.loads(json.dumps({"body":body}))["body"],body)

    def test_known_canonical_unicode_digest_is_unchanged(self):
        value={"agent_operations":[],"architecture_decisions":[],"description":"Descripción ñ",
            "objective":"¿Máquina?","tasks":[],"version":2}
        self.assertEqual(hashlib.sha256(canonical_json(value).encode()).hexdigest(),
            "1ce811682f959f093838a8663b84b8ce65ccf8566b01b811df210ec49055aedd")


if __name__ == "__main__":unittest.main()
