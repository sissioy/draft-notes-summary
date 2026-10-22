from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, replace
from typing import Any

from .constants import MODES
from .ollama import NoteDraft
from .prompts import note_prompt_for_mode


@dataclass(frozen=True)
class TopicCard:
    id: str
    capture_ids: list[str]
    mode: str
    title: str
    summary: str
    keywords: list[str]
    material: str
    sources: list[str]
    assets: list[str]
    embedding: list[float]
    verification_needed: bool = False


@dataclass
class TopicCluster:
    id: str
    mode: str
    cards: list[TopicCard]
    centroid: list[float]


@dataclass(frozen=True)
class GeneratedNote:
    id: str
    mode: str
    capture_ids: list[str]
    assets: list[str]
    sources: list[str]
    draft: NoteDraft
    verification_needed: bool = False


@dataclass(frozen=True)
class ModeDecision:
    mode: str
    reason: str
    verification_needed: bool


class TopicPipeline:
    def __init__(
        self,
        ollama: Any,
        categories: list[str],
        max_topics: int,
        grouping_threshold: float,
    ):
        self.ollama = ollama
        self.categories = categories
        self.max_topics = max_topics
        self.grouping_threshold = grouping_threshold

    def cards_for_capture(
        self,
        capture_id: str,
        mode: str,
        material: str,
        sources: list[str],
        assets: list[str],
        verification_needed: bool = False,
    ) -> list[TopicCard]:
        prompt = f"""
你是知识资料切分器。请把一条输入按独立主题切分为 1 到 {self.max_topics} 个主题卡片。
处理模式: {MODES[mode]}

规则:
- 资料只有一个主题时必须只返回一个卡片。
- 只有主题可以独立成篇时才拆分，不能按段落机械拆分。
- summary 必须忠实于资料，不补写资料没有的信息。
- evidence 只保留该主题相关的事实和原文信息，不能混入其他主题。
- 输出 JSON: {{"topics":[{{"title":"主题标题","summary":"核心信息","keywords":["关键词"],"evidence":"相关事实"}}]}}

资料:
{material[:60000]}
""".strip()
        normalized = []
        for attempt in range(2):
            try:
                data = _generate_json(
                    self.ollama,
                    prompt + ("\n请修正输出并严格遵守 JSON 格式。" if attempt else ""),
                    mode,
                )
            except RuntimeError:
                if attempt:
                    raise
                continue
            raw_topics = data.get("topics")
            if isinstance(raw_topics, list):
                for raw in raw_topics[: self.max_topics]:
                    if not isinstance(raw, dict):
                        continue
                    title = str(raw.get("title") or "").strip()
                    summary = str(raw.get("summary") or "").strip()
                    evidence = str(raw.get("evidence") or summary).strip()
                    keywords = [str(item).strip() for item in raw.get("keywords", []) if str(item).strip()]
                    if title and summary and evidence:
                        normalized.append((title, summary, keywords[:10], evidence))
            if normalized:
                break
        if not normalized:
            raise RuntimeError("topic extraction returned invalid topics")
        return [
            TopicCard(
                id=str(uuid.uuid4()),
                capture_ids=[capture_id],
                mode=mode,
                title=title,
                summary=summary,
                keywords=keywords,
                material=evidence,
                sources=sources,
                assets=assets,
                embedding=[],
                verification_needed=verification_needed,
            )
            for title, summary, keywords, evidence in normalized
        ]

    def classify_mode(self, material: str) -> ModeDecision:
        prompt = f"""
你是知识整理路由器。根据完整资料选择且只选择一种处理模式。

模式规则:
- explain: 核心价值是解释术语、机制、原理或概念之间的关系。
- supplement: 来源存在明显背景缺口，补充上下文、相关知识或事实查证会显著提高价值。
- summary: 其他情况，提炼来源的核心事实、观点、步骤和结论。

verification_needed 仅在 supplement 涉及时效性事实，或医疗、金融、法律等高风险事实时为 true。
输出 JSON: {{"mode":"explain|supplement|summary","reason":"简短理由","verification_needed":false}}

资料:
{material[:60000]}
""".strip()
        for attempt in range(2):
            try:
                data = _generate_json(
                    self.ollama,
                    prompt + ("\n请严格修正为指定 JSON。" if attempt else ""),
                    "summary",
                )
            except RuntimeError:
                continue
            mode = str(data.get("mode") or "").strip()
            if mode in {"summary", "explain", "supplement"}:
                return ModeDecision(
                    mode=mode,
                    reason=str(data.get("reason") or "").strip()[:200],
                    verification_needed=bool(data.get("verification_needed", False)),
                )
        return ModeDecision("summary", "自动判断失败，回退为总结", False)

    def embed_cards(self, cards: list[TopicCard]) -> list[TopicCard]:
        embeddings = self.ollama.embed([f"{card.title}\n{card.summary}" for card in cards])
        return [replace(card, embedding=embedding) for card, embedding in zip(cards, embeddings)]

    def cluster(self, cards: list[TopicCard]) -> list[TopicCluster]:
        clusters: list[TopicCluster] = []
        for card in cards:
            if card.mode == "merge_summary":
                forced = next(
                    (cluster for cluster in clusters if cluster.mode == "merge_summary"),
                    None,
                )
                if forced is not None:
                    forced.cards.append(card)
                    forced.centroid = mean_embedding(
                        [item.embedding for item in forced.cards]
                    )
                    continue
            candidates = sorted(
                (
                    (cosine_similarity(card.embedding, cluster.centroid), cluster)
                    for cluster in clusters
                    if cluster.mode == card.mode
                ),
                key=lambda item: item[0],
                reverse=True,
            )
            merged = False
            for score, cluster in candidates:
                if score < self.grouping_threshold:
                    break
                if self._confirm_merge(card, cluster):
                    cluster.cards.append(card)
                    cluster.centroid = mean_embedding([item.embedding for item in cluster.cards])
                    merged = True
                    break
            if not merged:
                clusters.append(
                    TopicCluster(
                        id=str(uuid.uuid4()),
                        mode=card.mode,
                        cards=[card],
                        centroid=list(card.embedding),
                    )
                )
        return clusters

    def generate_note(self, cluster: TopicCluster) -> GeneratedNote:
        capture_ids = _unique(value for card in cluster.cards for value in card.capture_ids)
        sources = _unique(value for card in cluster.cards for value in card.sources if value)
        assets = _unique(value for card in cluster.cards for value in card.assets)
        cards_text = "\n\n---\n\n".join(
            f"主题: {card.title}\n摘要: {card.summary}\n原始资料:\n{card.material[:30000]}"
            for card in cluster.cards
        )
        verification_needed = any(
            card.verification_needed for card in cluster.cards
        )
        if len(cards_text) <= 70000:
            draft = self._generate_draft(
                cluster.mode,
                cards_text,
                verification_needed,
            )
        else:
            chunk_drafts = [
                self._generate_draft(
                    cluster.mode,
                    chunk,
                    verification_needed,
                )
                for chunk in _text_chunks(cards_text, 50000)
            ]
            merged_material = "\n\n--- 分块结果 ---\n\n".join(
                (
                    f"分块标题: {item.title}\n"
                    f"分类: {item.category}\n"
                    f"标签: {'、'.join(item.tags)}\n"
                    f"正文:\n{item.body}"
                )
                for item in chunk_drafts
            )
            draft = self._generate_draft(
                cluster.mode,
                merged_material,
                verification_needed,
            )
        return GeneratedNote(
            id=str(uuid.uuid4()),
            mode=cluster.mode,
            capture_ids=capture_ids,
            assets=assets,
            sources=sources,
            draft=draft,
            verification_needed=verification_needed,
        )

    def _generate_draft(
        self,
        mode: str,
        material: str,
        verification_needed: bool,
    ) -> NoteDraft:
        prompt = note_prompt_for_mode(
            mode,
            self.categories,
            material,
            verification_needed,
        )
        for attempt in range(2):
            try:
                data = _generate_json(
                    self.ollama,
                    prompt + ("\n上一次字段或分类不合法，请严格修正 JSON。" if attempt else ""),
                    mode,
                )
            except RuntimeError:
                if attempt:
                    raise
                continue
            try:
                return self._note_from_json(data)
            except RuntimeError:
                if attempt:
                    raise
        raise RuntimeError("note generation returned no draft")

    def generate_digest(self, batch_id: str, notes: list[GeneratedNote], manual_links: list[dict[str, str]]) -> NoteDraft:
        note_list = "\n".join(
            f"- [{note.draft.category}] {note.draft.title}: 来源 {len(note.capture_ids)} 条"
            for note in notes
        )
        failed = "\n".join(f"- {item.get('url', '')}: {item.get('error', '')}" for item in manual_links)
        prompt = f"""
请为知识整理批次 {batch_id} 生成一篇中文 Markdown 总览。
按分类组织，概括本期主题之间的联系，列出笔记标题，并给出后续值得关注的问题。
不得编造笔记列表之外的内容。失败链接只作为待处理项目列出。
输出 JSON: {{"title":"{batch_id} 总览","body":"Markdown 正文"}}

笔记:
{note_list}

待处理链接:
{failed or '无'}
""".strip()
        title = ""
        body = ""
        for attempt in range(2):
            try:
                data = _generate_json(
                    self.ollama,
                    prompt + ("\n请修正并输出非空 JSON 字段。" if attempt else ""),
                    "summary",
                )
            except RuntimeError:
                if attempt:
                    raise
                continue
            title = str(data.get("title") or f"{batch_id} 总览").strip()
            body = str(data.get("body") or "").strip()
            if body:
                break
        if not body:
            raise RuntimeError("digest generation returned empty body")
        return NoteDraft(title, f"每周五总结/{batch_id[:4]}", ["周期总结"], body)

    def _confirm_merge(self, card: TopicCard, cluster: TopicCluster) -> bool:
        existing = "\n".join(f"- {item.title}: {item.summary}" for item in cluster.cards)
        prompt = f"""
判断新主题和已有主题组是否应合并成同一篇知识笔记。
只有核心研究对象和主要问题相同时才合并；仅共享宽泛领域不合并。
输出 JSON: {{"merge":true}} 或 {{"merge":false}}。

已有主题组:
{existing}

新主题:
{card.title}: {card.summary}
""".strip()
        try:
            data = _generate_json(self.ollama, prompt, "summary")
        except RuntimeError:
            return False
        return data.get("merge") is True

    def _note_from_json(self, data: dict[str, Any]) -> NoteDraft:
        title = str(data.get("title") or "").strip()
        category = str(data.get("category") or "").strip()
        body = str(data.get("body") or "").strip()
        tags = [str(item).strip() for item in data.get("tags", []) if str(item).strip()]
        if not title or not body or category not in self.categories:
            raise RuntimeError("note generation returned invalid fields or category")
        return NoteDraft(title[:80], category, tags[:12], body)


def cosine_similarity(left: list[float], right: list[float]) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    numerator = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if not left_norm or not right_norm:
        return 0.0
    return numerator / (left_norm * right_norm)


def mean_embedding(embeddings: list[list[float]]) -> list[float]:
    if not embeddings:
        return []
    return [sum(values) / len(embeddings) for values in zip(*embeddings)]


def _unique(values) -> list[str]:
    return list(dict.fromkeys(values))


def _generate_json(client: Any, prompt: str, mode: str) -> dict[str, Any]:
    try:
        return client.generate_json(prompt, mode=mode)
    except TypeError as exc:
        if "unexpected keyword argument" not in str(exc):
            raise
        return client.generate_json(prompt)


def _text_chunks(value: str, size: int) -> list[str]:
    chunks = []
    start = 0
    while start < len(value):
        end = min(len(value), start + size)
        if end < len(value):
            boundary = value.rfind("\n", start, end)
            if boundary > start + size // 2:
                end = boundary
        chunks.append(value[start:end])
        start = end
    return chunks
