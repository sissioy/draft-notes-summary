from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from .markdown import escape_yaml, safe_filename
from .ollama import NoteDraft
from .topics import GeneratedNote, TopicCard


class BatchBundleWriter:
    def __init__(self, work_root: Path):
        self.work_root = work_root

    def write(
        self,
        batch_id: str,
        cards: list[TopicCard],
        notes: list[GeneratedNote],
        digest: NoteDraft,
        manual_links: list[dict[str, str]],
        capture_ids: list[str],
    ) -> tuple[Path, dict]:
        if not re.fullmatch(r"[A-Za-z0-9._-]+", batch_id):
            raise ValueError("invalid batch id")
        root = self.work_root / batch_id
        if root.exists():
            shutil.rmtree(root)
        (root / "notes").mkdir(parents=True)
        (root / "digest").mkdir()
        (root / "manual").mkdir()

        note_records = []
        generated_capture_ids = set()
        import_lines = [f"# MWeb 导入清单: {batch_id}", ""]
        for note in notes:
            generated_capture_ids.update(note.capture_ids)
            category_folder = root / "notes" / category_folder_name(note.draft.category)
            category_folder.mkdir(parents=True, exist_ok=True)
            note_path = category_folder / f"{safe_filename(note.draft.title)}--{note.id}.md"
            image_lines = self._copy_assets(note, category_folder)
            source_lines = [f"- {url}" for url in note.sources if url]
            text = [
                "---",
                f"title: {escape_yaml(note.draft.title)}",
                f"link_notes_id: {escape_yaml(note.id)}",
                f"mode: {note.mode}",
                f"category: {escape_yaml(note.draft.category)}",
                f"tags: [{', '.join(escape_yaml(tag) for tag in note.draft.tags)}]",
                "---",
                "",
                note.draft.body.strip(),
            ]
            if source_lines:
                text.extend(["", "## 来源", "", *source_lines])
            if image_lines:
                text.extend(["", "## 原始附件", "", *image_lines])
            note_path.write_text("\n".join(text).strip() + "\n", encoding="utf-8")
            relative = note_path.relative_to(root).as_posix()
            note_records.append(
                {
                    "id": note.id,
                    "title": note.draft.title,
                    "category": note.draft.category,
                    "mode": note.mode,
                    "capture_ids": note.capture_ids,
                    "output_path": relative,
                }
            )
            import_lines.append(f"- `{category_folder.relative_to(root)}` -> `{note.draft.category}`")

        digest_path = root / "digest" / f"{safe_filename(digest.title)}.md"
        digest_path.write_text(digest.body.strip() + "\n", encoding="utf-8")
        import_lines.extend(
            [
                "",
                f"- `{digest_path.relative_to(root)}` -> `{digest.category}`",
                "",
                "导入完成后，在 Telegram 中点击 `已导入 MWeb`。",
            ]
        )

        manual_path = root / "manual" / "待人工处理链接.md"
        manual_text = ["# 待人工处理链接", ""]
        if manual_links:
            for item in manual_links:
                manual_text.extend(
                    [
                        f"## {item.get('title') or item.get('url') or '未知链接'}",
                        "",
                        f"- URL: {item.get('url', '')}",
                        f"- 任务: {item.get('capture_id', '')}",
                        f"- 原因: {item.get('error', '')}",
                        "",
                    ]
                )
        else:
            manual_text.append("无。")
        manual_path.write_text("\n".join(manual_text).strip() + "\n", encoding="utf-8")

        root.joinpath("IMPORT.md").write_text(
            "\n".join(dict.fromkeys(import_lines)).strip() + "\n",
            encoding="utf-8",
        )
        manual_capture_ids = {item["capture_id"] for item in manual_links if item.get("capture_id")}
        statuses = {
            capture_id: "generated" if capture_id in generated_capture_ids else "manual"
            for capture_id in capture_ids
        }
        for capture_id in manual_capture_ids - generated_capture_ids:
            statuses[capture_id] = "manual"
        manifest = {
            "schema_version": 1,
            "batch_id": batch_id,
            "topic_cards": [
                {
                    "id": card.id,
                    "mode": card.mode,
                    "title": card.title,
                    "summary": card.summary,
                    "keywords": card.keywords,
                    "capture_ids": card.capture_ids,
                    "embedding": card.embedding,
                }
                for card in cards
            ],
            "notes": note_records,
            "manual_links": manual_links,
            "capture_statuses": statuses,
            "digest": digest_path.relative_to(root).as_posix(),
        }
        root.joinpath("manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        archive = Path(shutil.make_archive(str(root), "zip", root_dir=root.parent, base_dir=root.name))
        return archive, manifest

    def _copy_assets(self, note: GeneratedNote, category_folder: Path) -> list[str]:
        lines = []
        media = category_folder / "media" / note.id
        for raw in note.assets:
            source = Path(raw)
            if not source.is_file():
                continue
            media.mkdir(parents=True, exist_ok=True)
            target = media / safe_filename(source.name)
            if target.exists():
                target = media / f"{target.stem}-{len(lines) + 1}{target.suffix}"
            shutil.copy2(source, target)
            relative = target.relative_to(category_folder).as_posix()
            if target.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic"}:
                lines.append(f"![{target.name}]({relative})")
            else:
                lines.append(f"[{target.name}]({relative})")
        return lines


def category_folder_name(category: str) -> str:
    return safe_filename(category.replace("/", "__"))
