"""
流水线编排引擎
串联各Agent完成任务，管理并发、修订循环、状态广播

工作流程：
灵感 → 世界观构建 → 并行章节生成 → 质量评估 → 修订循环 → 多平台适配 → 完成
"""

import time
import json
import threading
from pathlib import Path

from core.llm_client import LLMClient
from core.config import load_config
from core.world_agent import WorldBuilderAgent
from core.outline_agent import OutlineBuilderAgent
from core.continuation_outline_agent import ContinuationOutlineAgent
from core.chapter_agent import ChapterGeneratorAgent
from core.judge_agent import JudgeAgent
from core.quality_agent import QualityEvaluatorAgent
from core.revision_agent import RevisionAgent
from core.adapter_agent import PlatformAdapterAgent
from core.project_manager import (
    create_project, save_world_view, save_chapter,
    save_project_summary, load_project_summary,
    export_to_txt, export_to_markdown,
    load_world_view, load_outline,
    load_all_chapters_map, load_legacy_package,
    save_batch_outline, load_batch_outline,
    list_batch_outlines, get_next_batch_number,
    load_all_chapters, adaptation_exists, save_adaptation,
    build_timeline_snapshot, save_timeline_snapshot,
)


class _Signal:
    """流水线信号：emit 时直接发布到 EventBroker，并调用本地订阅者。

    不再使用 Qt 信号——PyQt6 信号在没有事件循环时会阻塞，而本项目的 emit
    全部来自 worker 线程。
    """
    def __init__(self, event_name, *arg_names, **fixed_kwargs):
        self.event_name = event_name
        self.arg_names = arg_names
        self.fixed_kwargs = fixed_kwargs
        self._callbacks = []
        self._lock = threading.RLock()

    def connect(self, callback):
        """注册本地订阅者（可多个；此前只保留最后一个，属隐患）。"""
        with self._lock:
            self._callbacks.append(callback)
        return callback

    def emit(self, *args):
        from api.events import event_broker
        if len(self.arg_names) == 1 and self.arg_names[0] == "data" and not self.fixed_kwargs:
            # 单 "data" 参数事件直接发布值，避免 {"data": {...}} 嵌套
            event_broker.publish(self.event_name, args[0])
        else:
            kwargs = dict(zip(self.arg_names, args))
            kwargs.update(self.fixed_kwargs)
            event_broker.publish(self.event_name, kwargs)

        with self._lock:
            callbacks = list(self._callbacks)
        for callback in callbacks:
            try:
                callback(*args)
            except Exception:
                import traceback
                traceback.print_exc()


class NovelPipeline:
    """小说生成流水线引擎"""

    def __init__(self, parent=None):
        # 使用 _Signal 替代 Qt 信号，避免跨线程阻塞
        self.signals = type('Signals', (), {
            'log_signal': _Signal("log", "source", "message"),
            'stage_started': _Signal("stage", "stage", status="started"),
            'stage_completed': _Signal("stage", "stage", status="completed"),
            'stage_error': _Signal("pipeline_error", "stage", "error"),
            'overall_progress': _Signal("progress", "overall"),
            'world_view_ready': _Signal("world_view_ready", "data"),
            'outline_ready': _Signal("outline_ready", "data"),
            'chapter_ready': _Signal("chapter_ready", "data"),
            'evaluation_ready': _Signal("evaluation_ready", "data"),
            'revision_ready': _Signal("revision_ready", "data"),
            'adaptation_ready': _Signal("adaptation_ready", "data"),
            'pipeline_finished': _Signal("pipeline_finished", "data"),
            'outline_review_ready': _Signal("outline_review_ready", "data"),
            'continuation_outline_ready': _Signal("continuation_outline_ready", "data"),
            'continuation_progress': _Signal("continuation_progress", "text", "progress"),
            'world_view_review_ready': _Signal("world_view_review_ready", "data"),
            'generation_started': _Signal("generation_started"),
            'token_update': _Signal("token_update", "agent", "tokens"),
            'chapter_progress': _Signal("chapter_progress", "chapter_index", "progress", "status"),
        })()
        self.config = load_config()
        self.llm = None
        self.project_dir = None
        self.world_view = None
        self.outline = None          # 详细大纲（OutlineBuilderAgent 产出）
        self.chapters = []
        self.evaluations = {}
        self.adaptations = {}

        # 流水线状态
        self.is_running = False
        self.current_stage = ""
        self._chapter_count = 0
        self._completed_chapters = 0
        self._pause_requested = False
        self._pending_chapter_workers = 0
        self._budget_warned = False            # 成本门禁是否已发过 80% 告警
        self._persona_failures = {}            # 人格连续失败计数（竞稿模式）
        # 竞稿候选稿的全局并发闸门（按 concurrency 懒建，见 _contest_semaphore）
        self._persona_semaphore = None
        self._persona_semaphore_size = 0

        # 修订循环状态
        self._revision_queue = []
        self._revision_in_progress = False

        # ---- 大纲审阅状态 ----
        self._pending_outline = None          # 待审阅的详细大纲
        self._outline_reviewing = False       # 是否在大纲审阅检查点暂停
        self._pending_resume_outline = None   # 恢复场景：确认大纲后补缺失章节用
        self._pending_world_view = None       # 待审阅的世界观
        self._world_view_reviewing = False

        # ---- 章节收尾幂等标记 ----
        self._chapter_lock = threading.Lock()
        self._chapters_finalized = False      # 所有章节 worker 是否已收尾
        self._evaluation_started = False      # 是否已进入评估（防止重复触发）

        # ---- 续写状态 ----
        self._continuation_outline = None     # 待审阅的续写大纲
        self._continuation_guidance = ""       # 用户给的本批续写指引
        self._continuation_batch = 0          # 本批批次号
        self._continuation_batch_count = 5    # 本批计划章数（供重试续写大纲用）
        self._continuation_legacy = None      # 遗产包缓存

        self._outline_for_chapters = None     # 当前用于章节生成的大纲（可能是续写批次的）

        # ---- 重试支持 ----
        self._last_inspiration = None         # 保存灵感文本，供世界构建重试用
        self._last_chapter_count = None       # 保存章节数
        self._failed_stage = None             # 记录失败阶段名

    def initialize(self, api_key: str = None):
        """初始化LLM客户端"""
        # 每次启动、恢复或续写前重新读取配置，使设置页保存后立即生效。
        self.config = load_config()
        if api_key is None:
            api_key = self.config.get("api_key", "")
        self.llm = LLMClient(
            api_key=api_key,
            base_url=self.config.get("base_url"),
            model=self.config.get("model"),
            timeout=self.config.get("timeout", 300),
        )
        self.llm.configure_budget(
            max_cost_usd=self.config.get("budget_max_cost_usd", 0.0),
            price_input_per_mtok=self.config.get("budget_price_input_per_mtok", 3.0),
            price_output_per_mtok=self.config.get("budget_price_output_per_mtok", 15.0),
        )
        self._budget_warned = False
        self._persona_failures = {}
        budget = self.llm.budget_status()
        budget_hint = (f" | 成本上限 ${budget['limit_usd']:.2f}"
                       if budget["limit_usd"] > 0 else " | 成本不限")
        self.signals.log_signal.emit(
            "Pipeline",
            f"LLM客户端初始化完成 | Anthropic Messages API | 模型: {self.llm.model}"
            + budget_hint
        )

    def start(self, inspiration: str, chapter_count: int = None, chapter_length: int = None):
        """
        启动完整流水线
        """
        if self.is_running:
            self.signals.log_signal.emit("Pipeline", "⚠️ 流水线已在运行中")
            return

        if not self.llm:
            self.initialize()

        # 参数准备
        if chapter_count is None:
            chapter_count = self.config.get("default_chapter_count", 5)
        if chapter_length is None:
            chapter_length = self.config.get("default_chapter_length", 3000)

        self.is_running = True
        self._pause_requested = False
        self.chapters = []
        self.evaluations = {}
        self.adaptations = {}
        self._chapter_count = chapter_count
        self._chapter_length = chapter_length  # 保存供后续阶段使用
        self._last_inspiration = inspiration    # 保存供重试用
        self._last_chapter_count = chapter_count
        self._completed_chapters = 0
        self._chapter_results = {}
        self._chapter_completed_count = 0
        self._pending_chapter_workers = 0
        # 清掉上一部作品残留，避免续写/重跑时串用旧大纲与旧评分
        self.world_view = None
        self.outline = None
        self._outline_for_chapters = None
        self._failed_stage = None
        self._chapters_finalized = False
        self._evaluation_started = False
        self._continuation_new_indices = None

        # 创建项目目录
        safe_name = inspiration[:20] if inspiration else "untitled"
        self.project_dir = create_project(safe_name)

        self.signals.log_signal.emit("Pipeline", f"🚀 流水线启动 | 灵感: {inspiration[:30]}... | {chapter_count}章")
        self.signals.overall_progress.emit(0)

        # 在后台线程运行流水线（避免阻塞GUI）
        def run_pipeline():
            try:
                self._build_world_view(inspiration, chapter_count)
            except Exception as e:
                self.signals.log_signal.emit("Pipeline", f"❌ 流水线异常: {e}")

        self._pipeline_thread = threading.Thread(target=run_pipeline, daemon=True)
        self._pipeline_thread.start()


    def _build_world_view(self, inspiration: str, chapter_count: int):
        """Step 1: 构建世界观"""
        import logging
        logger = logging.getLogger("novel-factory.pipeline")
        self.current_stage = "world_building"
        logger.info("[PIPELINE DEBUG] _build_world_view called")  # DEBUG
        self.signals.stage_started.emit("世界观构建")
        logger.info("[PIPELINE DEBUG] stage_started emitted")  # DEBUG
        self.signals.log_signal.emit("Pipeline", "📖 [1/5] 世界观构建Agent 启动...")
        logger.info("[PIPELINE DEBUG] log emitted")  # DEBUG

        agent = WorldBuilderAgent(self.llm)

        # 连接信号以转发
        agent.log_signal.connect(lambda name, msg: self.signals.log_signal.emit(name, msg))
        agent.progress_signal.connect(lambda name, pct: (
            self.signals.overall_progress.emit(int(pct * 0.15)),  # 世界观占15%
            self.signals.chapter_progress.emit(0, pct, "世界观构建中")
        ))

        try:
            result = agent.run({
                "inspiration": inspiration,
                "chapter_count": chapter_count
            })

            if "error" in result:
                if self._finalize_pause_if_requested():
                    return
                self.signals.stage_error.emit("世界观构建", result["error"])
                self._handle_error(f"世界观构建失败: {result['error']}")
                return

            self.world_view = result

            # 保存世界观
            if self.project_dir:
                save_world_view(self.project_dir, result)
                save_project_summary(self.project_dir, {
                    "inspiration": inspiration,
                    "title": result.get("title", ""),
                    "chapter_count": chapter_count,
                    "chapter_length": self._chapter_length,
                    "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "status": "generating"
                })

            # ---- 世界观审查检查点：暂停流水线，等用户审阅 ----
            self._pending_world_view = result
            self._world_view_reviewing = True
            self.signals.world_view_ready.emit(result)
            self.signals.stage_completed.emit("世界观构建")
            self.signals.log_signal.emit(
                "Pipeline",
                f"✅ 世界观构建完成: {result.get('title', '')} — 等待用户审阅")
            self.signals.world_view_review_ready.emit(result)
            # 注意：不调用 _build_outline；等用户在 main_window 里调
            # confirm_world_view() / discard_world_view() 后再继续。

        except Exception as e:
            self.signals.stage_error.emit("世界观构建", str(e))
            self._handle_error(f"世界观构建异常: {e}")

    def _build_outline(self, world_view: dict, resume_existing: dict = None):
        """Step 1.5: 根据世界观生成详细大纲（消除章节间矛盾）"""
        self.current_stage = "outline_generation"
        self.signals.stage_started.emit("大纲生成")
        self.signals.log_signal.emit("Pipeline", "📋 [1.5] 大纲生成Agent 启动...")

        # 世界观没有章节大纲时直接报错。否则这里会"成功"产出一份 0 章大纲，
        # 用户确认后才在章节生成阶段失败，且错误提示与真正原因（世界观缺大纲）
        # 毫不相关——重试也只能重试大纲，形成死循环。
        coarse = world_view.get("chapter_outline") if isinstance(world_view, dict) else None
        if not isinstance(coarse, list) or not coarse:
            message = "世界观中没有章节大纲，无法生成详细大纲，请重新生成世界观"
            self.signals.stage_error.emit("大纲生成", message)
            self._handle_error(message)
            return

        agent = OutlineBuilderAgent(
            self.llm,
            temperature=self.config.get("outline_temperature", 0.7),
            max_tokens=self.config.get("outline_max_tokens", 8192),
        )
        agent.log_signal.connect(lambda name, msg: self.signals.log_signal.emit(name, msg))
        agent.progress_signal.connect(lambda name, pct: (
            self.signals.overall_progress.emit(10 + int(pct * 0.15)),  # 大纲占 10%-25%
            self.signals.chapter_progress.emit(0, int(pct * 0.15), "生成详细大纲")
        ))

        try:
            result = agent.run({"world_view": world_view})

            if "error" in result and not result.get("chapters"):
                if self._finalize_pause_if_requested():
                    return
                self.signals.stage_error.emit("大纲生成", result["error"])
                self._handle_error(f"大纲生成失败: {result['error']}")
                return

            self.outline = result
            self._outline_for_chapters = result

            # 大纲质量检测：检查是否有足够章节包含实际剧情
            chapters = result.get("chapters", [])
            meaningful = [
                ch for ch in chapters
                if isinstance(ch, dict) and len(str(ch.get("plot_detail", "")).strip()) >= 20
            ]
            if chapters and len(meaningful) < max(1, len(chapters) * 0.3):
                # 少于30%章节有有效剧情 → 视为生成失败，允许重试
                self._handle_error(
                    f"大纲生成质量过低：{len(chapters)}章中仅{len(meaningful)}章包含有效剧情，"
                    f"建议重试")
                return

            # 保存大纲到项目目录
            if self.project_dir:
                import json
                from pathlib import Path
                outline_path = Path(self.project_dir) / "outline.json"
                outline_path.write_text(
                    json.dumps(result, ensure_ascii=False, indent=2),
                    encoding="utf-8"
                )

            self.signals.outline_ready.emit(result)
            self.signals.stage_completed.emit("大纲生成")
            rules = len(result.get("consistency_rules", []))
            arcs = len(result.get("character_arcs", {}))
            ch_count = len(result.get("chapters", []))
            self.signals.log_signal.emit(
                "Pipeline",
                f"✅ 大纲生成完成：{ch_count} 章详细大纲，{rules} 条一致性规则，{arcs} 条角色弧线"
            )

            # ---- 大纲审阅检查点：暂停流水线，等用户审阅 ----
            self._pending_outline = result
            self._outline_reviewing = True
            self._pending_resume_outline = resume_existing
            self.signals.log_signal.emit(
                "Pipeline",
                "📋 大纲已生成，等待用户审阅确认..."
            )
            self.signals.outline_review_ready.emit(result)
            # 注意：不调用 _generate_chapters；等用户调 confirm_outline() 后再继续。

        except Exception as e:
            self.signals.stage_error.emit("大纲生成", str(e))
            self._handle_error(f"大纲生成异常: {e}")

    def _get_consistency_rules(self) -> list:
        """收集一致性规则（质量评估 / 修订时使用）。"""
        outline = self._outline_for_chapters if self._outline_for_chapters else self.outline
        if outline and isinstance(outline.get("consistency_rules"), list):
            return list(outline.get("consistency_rules", []))
        return []

    def _quality_threshold(self) -> float:
        """配置的质量通过线，注入评估 prompt 供模型判定 pass。"""
        try:
            return float(self.config.get("quality_threshold", 7.0))
        except (TypeError, ValueError):
            return 7.0

    def _active_outline(self) -> dict | None:
        """当前生效的详细大纲：续写场景为该批次大纲，否则为全书大纲。"""
        return self._outline_for_chapters or self.outline

    def _chapter_outline_for(self, chapter_index: int) -> dict:
        """取某章的细粒度大纲条目（含 key_events / characters_present / cliffhanger）。

        为什么必须收敛到这一个入口：初评与修订后的重评如果取到不同的大纲
        （历史上初评用细大纲、重评用世界观阶段的粗大纲），两次打分依据不同、
        分数不可比，收敛判断随即失真。

        字段来源：粗大纲（WorldBuilderAgent）只有 title/summary，细大纲
        （OutlineBuilderAgent）才有 key_events / characters_present，因此这里
        做合并——粗大纲兜底基础字段，细大纲覆盖并补齐可校验字段。
        """
        outline = self._active_outline() or {}
        chapters = outline.get("chapters", []) if isinstance(outline, dict) else []

        fine: dict = {}
        if isinstance(chapters, list):
            for ch in chapters:
                if isinstance(ch, dict) and ch.get("chapter_index") == chapter_index:
                    fine = ch
                    break
            else:
                # 回退：按位置匹配，但**仅当大纲确实是 1 基编号**时才允许。
                # 续写批次大纲用的是绝对章号（如 11..15），按位置取会把第 11 章
                # 的条目错配给第 1 章——正是这个错配让初评与重评依据不同。
                first = chapters[0] if chapters else None
                first_idx = first.get("chapter_index") if isinstance(first, dict) else None
                if first_idx in (None, 1) and 1 <= chapter_index <= len(chapters):
                    candidate = chapters[chapter_index - 1]
                    if isinstance(candidate, dict):
                        fine = candidate

        coarse = self.world_view.get("chapter_outline", []) if self.world_view else []
        coarse_entry: dict = {}
        if isinstance(coarse, list) and 1 <= chapter_index <= len(coarse):
            candidate = coarse[chapter_index - 1]
            if isinstance(candidate, dict):
                coarse_entry = candidate

        return {**coarse_entry, **fine}

    def _build_outline_context(self) -> dict:
        """构建供章节生成使用的整体大纲上下文（一致性规则/全局弧线/全章概要）。"""
        outline = self._outline_for_chapters if self._outline_for_chapters else self.outline
        if not outline:
            return {"consistency_rules": [], "global_arc": {}, "all_chapters_summary": []}
        rules = outline.get("consistency_rules", [])
        all_summary = []
        for ch in outline.get("chapters", []):
            if isinstance(ch, dict):
                all_summary.append({
                    "chapter_index": ch.get("chapter_index"),
                    "title": ch.get("title", ""),
                    "plot_detail": ch.get("plot_detail", ""),
                    "foreshadowing": ch.get("foreshadowing", [])
                })
        return {
            "consistency_rules": rules,
            "global_arc": outline.get("global_arc", {}),
            "all_chapters_summary": all_summary
        }

    def _generate_chapters(self, target_length: int):
        """Step 2: 并行生成全部章节（新任务，大纲审阅确认后调用）。"""
        self.current_stage = "chapter_generation"
        self.signals.stage_started.emit("章节生成")

        coarse_outline = self.world_view.get("chapter_outline", [])
        if not isinstance(coarse_outline, list) or not coarse_outline:
            self._handle_error("世界观中没有章节大纲，无法生成章节")
            return

        outline_chapters = self.outline.get("chapters", []) if self.outline else []
        outline_detail_map = {
            self._get_chapter_index(chapter, position): chapter
            for position, chapter in enumerate(outline_chapters, start=1)
            if isinstance(chapter, dict)
        }

        # 计划章数以**实际大纲条数**为准：world agent 被要求生成 N 章，模型返回
        # N±1 章很常见。此前这里用的是"用户请求的章数"来初始化待完成 worker 计数，
        # 而线程却按大纲条数创建——大纲少一章，计数永远归不了零，流水线会永久停在
        # 章节生成阶段；大纲多一章则会在计数归零后反复触发评估/适配。
        total_needed = len(coarse_outline)
        requested = self._chapter_count
        if requested and requested != total_needed:
            self.signals.log_signal.emit(
                "Pipeline",
                f"⚠️ 大纲实际 {total_needed} 章，与请求的 {requested} 章不同，按大纲生成")
        self._chapter_count = total_needed
        self._last_chapter_count = total_needed
        self._total_chapters = total_needed
        self._chapter_results = {}
        self._chapter_completed_count = 0
        self._pending_chapter_workers = total_needed
        self._completed_chapters = 0
        self._chapters_finalized = False
        self._evaluation_started = False

        self.signals.log_signal.emit(
            "Pipeline", f"✍️ [2/5] 并行生成 {total_needed} 章...")

        import threading
        self._semaphore = threading.Semaphore(self.config.get("concurrency", 2))
        self._chapter_lock = threading.Lock()
        outline_context = self._build_outline_context()

        for position, outline_entry in enumerate(coarse_outline, start=1):
            chapter_index = self._get_chapter_index(outline_entry, position)
            # 生成全部章节时所有线程同时启动，上一章此时还没落盘——所以"前情提要"
            # 只能取**大纲**里上一章的细纲，取 _chapter_results 永远是空串。
            previous = outline_detail_map.get(chapter_index - 1, {})
            if not previous and position >= 2:
                previous = coarse_outline[position - 2]
            outline_chapter = outline_detail_map.get(chapter_index, {})
            input_data = {
                "world_view": self.world_view,
                "chapter_outline": outline_entry,
                "chapter_index": chapter_index,
                "target_length": target_length,
                "previous_chapter_summary": (previous.get("plot_detail")
                                             or previous.get("summary", "")),
                "outline_chapter": outline_chapter,
                "outline_context": outline_context,
                "character_arcs": self.outline.get("character_arcs", {}) if self.outline else {},
            }
            threading.Thread(
                target=self._gen_chapter_worker,
                args=(position - 1, input_data),
                daemon=True,
            ).start()

    def _active_personas(self) -> list[dict]:
        """解析竞稿人格配置，并剔除连续失败过多者。

        配置格式：每行一个人格「名称|风格描述」（`#` 开头的行为注释）。
        返回空列表或单元素列表时走单 Writer 模式，不产生任何额外调用。
        某人格连续失败 3 次即自动弃权，避免一个坏配置拖垮整本书的生成。
        """
        raw = self.config.get("chapter_personas") or ""
        personas: list[dict] = []
        seen: set = set()
        for line in str(raw).splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            name, _, style = line.partition("|")
            name, style = name.strip(), style.strip()
            if name and style and name not in seen:
                seen.add(name)
                personas.append({"name": name, "style": style})

        failures = getattr(self, "_persona_failures", None) or {}
        return [p for p in personas if failures.get(p["name"], 0) < 3]

    def _contest_semaphore(self) -> threading.Semaphore:
        """竞稿候选稿的**全局**并发闸门。

        章节级信号量只保证"同时处理几章"，而每章会派生 N 个候选请求，于是总
        在途请求数是「并发章数 × 人格数」。这个闸门按 concurrency 单独限流候选
        请求，使总在途数回到 concurrency 以内，避免把服务端打满。
        """
        size = max(1, int(self.config.get("concurrency", 3)))
        if self._persona_semaphore_size != size or self._persona_semaphore is None:
            self._persona_semaphore = threading.Semaphore(size)
            self._persona_semaphore_size = size
        return self._persona_semaphore

    def _generate_chapter_with_contest(self, position: int, input_data: dict,
                                       personas: list[dict]) -> dict:
        """竞稿：每个人格各写一稿，Judge 评分选优，中选稿成为本章正稿。

        候选稿并行，但受 `_contest_semaphore()` 全局限流（见其说明）。
        """
        contest_sem = self._contest_semaphore()
        chapter_index = input_data.get("chapter_index", position + 1)
        names = "、".join(p["name"] for p in personas)
        self.signals.log_signal.emit(
            "Pipeline", f"🏆 第{chapter_index}章竞稿：{len(personas)} 个人格并行创作（{names}）")

        candidates: list[dict] = []
        cand_lock = threading.Lock()

        def _write(persona: dict):
            name = persona["name"]
            try:
                agent = ChapterGeneratorAgent(
                    self.llm, agent_id=position, persona=persona)
                agent.log_signal.connect(
                    lambda n, msg: self.signals.log_signal.emit(n, msg))
                with contest_sem:
                    result = agent.run(input_data)
                content = result.get("content", "")
                if result.get("status") == "error" or len(content) < 200:
                    raise RuntimeError(result.get("error") or "候选稿内容过短")
                with cand_lock:
                    candidates.append({
                        "persona": name,
                        "content": content,
                        "result": result,
                    })
                    self._persona_failures[name] = 0
            except Exception as e:
                with cand_lock:
                    count = self._persona_failures.get(name, 0) + 1
                    self._persona_failures[name] = count
                self.signals.log_signal.emit(
                    "Pipeline",
                    f"⚠️ 第{chapter_index}章人格「{name}」候选稿失败"
                    f"（连续 {count} 次）: {e}")

        threads = [threading.Thread(target=_write, args=(p,), daemon=True)
                   for p in personas]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # 全部人格都失败 → 降级为单 Writer，保证这一章仍能产出
        if not candidates:
            self.signals.log_signal.emit(
                "Pipeline",
                f"⚠️ 第{chapter_index}章全部人格候选稿失败，降级为单 Writer 模式")
            agent = ChapterGeneratorAgent(self.llm, agent_id=position)
            agent.log_signal.connect(
                lambda name, msg: self.signals.log_signal.emit(name, msg))
            return agent.run(input_data)

        # 只有一稿时无需评审（省掉一次调用）
        if len(candidates) == 1:
            verdict = {"best_index": 0, "reason": "仅一稿，无需评选", "scores": []}
        else:
            judge = JudgeAgent(self.llm)
            judge.log_signal.connect(
                lambda name, msg: self.signals.log_signal.emit(name, msg))
            verdict = judge.run({
                "candidates": [
                    {"persona": c["persona"], "content": c["content"]}
                    for c in candidates
                ],
                "world_view": self.world_view,
                "chapter_outline": self._chapter_outline_for(chapter_index),
                "chapter_index": chapter_index,
                "target_length": self._chapter_length,
            })

        best_index = verdict.get("best_index", 0)
        if not isinstance(best_index, int) or not 0 <= best_index < len(candidates):
            best_index = 0
        winner = candidates[best_index]

        chapter = dict(winner["result"])
        chapter["persona"] = winner["persona"]
        chapter["candidates_count"] = len(candidates)
        chapter["judge_verdict"] = {
            "winner": winner["persona"],
            "reason": verdict.get("reason", ""),
            "scores": verdict.get("scores", []),
        }
        self.signals.log_signal.emit(
            "Pipeline",
            f"🏆 第{chapter_index}章竞稿完成：中选「{winner['persona']}」"
            f"（{len(candidates)} 稿参评）— {str(verdict.get('reason', ''))[:60]}")
        return chapter

    def _gen_chapter_worker(self, position: int, input_data: dict):
        """单个章节生成 worker（子线程运行）。"""
        chapter_index = input_data.get("chapter_index", position + 1)
        try:
            with self._semaphore:
                personas = self._active_personas()
                if len(personas) >= 2:
                    result = self._generate_chapter_with_contest(
                        position, input_data, personas)
                else:
                    agent = ChapterGeneratorAgent(self.llm, agent_id=position)
                    agent.log_signal.connect(
                        lambda name, msg: self.signals.log_signal.emit(name, msg))
                    result = agent.run(input_data)
                self._on_chapter_complete(position, result)
        except Exception as e:
            self.signals.log_signal.emit(
                "Pipeline", f"❌ 第{chapter_index}章生成异常: {e}")
            self._on_chapter_complete(position, {
                "chapter_index": chapter_index,
                "title": f"第{chapter_index}章",
                "content": f"[生成失败: {e}]",
                "summary": "",
                "word_count": 0,
                "status": "error",
                "error": str(e)
            })

    def _on_chapter_complete(self, position: int, chapter: dict):
        """单个章节生成完成后的处理：保存 + 进度更新。"""
        with self._chapter_lock:
            self._chapter_results[position] = chapter
            self._chapter_completed_count = len(self._chapter_results)
            self._completed_chapters = self._chapter_completed_count
            self._pending_chapter_workers = max(self._pending_chapter_workers - 1, 0)
            # 同步维护 self.chapters（按 0 基缓存键排序），供评估/修订使用
            self.chapters = [self._chapter_results[i] for i in sorted(self._chapter_results)]

        chapter_index = chapter.get("chapter_index", position + 1)
        self.signals.chapter_ready.emit(chapter)

        if self.project_dir:
            try:
                save_chapter(self.project_dir, chapter_index, chapter)
            except Exception as e:
                self.signals.log_signal.emit(
                    "Pipeline", f"⚠️ 第{chapter_index}章保存失败: {e}")

        total = max(self._total_chapters, 1)
        pct = min(100, int((self._chapter_completed_count / total) * 100))
        self.signals.overall_progress.emit(25 + int(pct * 0.35))  # 章节阶段 25%-60%
        self.signals.chapter_progress.emit(chapter_index, 100, "完成")

        self.signals.log_signal.emit(
            "Pipeline",
            f"✅ 第{chapter_index}章完成 ({chapter.get('word_count', 0)}字)，"
            f"{self._chapter_completed_count}/{total}")

        self._maybe_finalize_chapters()

    def _maybe_finalize_chapters(self):
        """所有章节都已完成时进入评估——且**只进入一次**。

        收尾必须幂等且线程安全：多个章节 worker 并发完成时，检查与置位
        必须在同一把锁内完成，避免同时进入评估与适配把 token 成倍烧掉。
        """
        lock = getattr(self, "_chapter_lock", None)
        if lock is not None:
            with lock:
                if self._pending_chapter_workers > 0:
                    return
                if getattr(self, "_chapters_finalized", False):
                    return
                self._chapters_finalized = True
        else:
            if self._pending_chapter_workers > 0:
                return
            if getattr(self, "_chapters_finalized", False):
                return
            self._chapters_finalized = True
        self._on_all_chapters_complete()

    def _on_all_chapters_complete(self):
        """所有章节生成完成，进入质量评估。"""
        if getattr(self, "_evaluation_started", False):
            return
        self._evaluation_started = True
        if self._finalize_pause_if_requested():
            return
        self.signals.stage_completed.emit("章节生成")
        self.signals.log_signal.emit(
            "Pipeline", f"✅ 全部 {self._chapter_completed_count} 章生成完成，进入质量评估...")
        # 续写场景只评估新章节
        new_only = bool(getattr(self, "_continuation_new_indices", None))
        self._evaluate_chapters(new_only=new_only)

    def _evaluate_chapters(self, new_only: bool = False):
        """Step 3: 质量评估。"""
        if self._finalize_pause_if_requested():
            return
        self.current_stage = "quality_evaluation"
        self.signals.stage_started.emit("质量评估")
        self.signals.log_signal.emit("Pipeline", "🔍 [3/5] 质量评估Agent 启动...")

        # 评估 Agent 在各自的 worker 内创建（并发安全），这里不再共享单例
        needs_revision = []
        passed = []

        if new_only and hasattr(self, "_continuation_new_indices") and self._continuation_new_indices:
            chapters_to_eval = [c for c in self.chapters
                                if c.get("chapter_index") in self._continuation_new_indices]
        else:
            chapters_to_eval = list(self.chapters)

        # 生成失败的章节正文是 "[生成失败: ...]" 这样的占位串，送去评估只会
        # 白烧一次调用、并让均分被 0 分拉低。直接排除，并在收尾时提示用户。
        failed_chapters = [c for c in chapters_to_eval if c.get("status") == "error"]
        if failed_chapters:
            chapters_to_eval = [c for c in chapters_to_eval if c.get("status") != "error"]
            self.signals.log_signal.emit(
                "Pipeline",
                f"⚠️ {len(failed_chapters)} 章生成失败，跳过质量评估："
                + "、".join(f"第{c.get('chapter_index')}章" for c in failed_chapters))

        if not chapters_to_eval:
            self._handle_error("全部章节生成失败，请检查模型配置后重试当前阶段")
            return

        total_to_eval = len(chapters_to_eval)
        concurrency = max(1, int(self.config.get("concurrency", 3)))
        self.signals.log_signal.emit(
            "Pipeline",
            f"评估范围: {total_to_eval} 章（并发 {concurrency} 路）"
            + ("｜仅新章节" if new_only else ""))

        # 评估是纯 LLM I/O 等待，逐章串行会把总时长拉成 N 倍，因此并发执行。
        # 分类在 worker 内完成以便实时推进度；汇总时按章节顺序遍历，保证
        # needs_revision 的顺序稳定可复现（不受线程完成先后影响）。
        semaphore = threading.Semaphore(concurrency)
        results: dict = {}          # position -> (outcome, chapter_index, evaluation)
        state_lock = threading.Lock()
        done = {"n": 0}

        def _eval_worker(position: int, chapter: dict):
            chapter_index = chapter.get("chapter_index", position + 1)
            self.signals.log_signal.emit("Pipeline", f"评估中: 第{chapter_index}章...")

            evaluation = None
            try:
                with semaphore:
                    worker_agent = QualityEvaluatorAgent(self.llm)
                    worker_agent.log_signal.connect(
                        lambda name, msg: self.signals.log_signal.emit(name, msg))
                    evaluation = worker_agent.run({
                        "content": chapter.get("content", ""),
                        "title": chapter.get("title", ""),
                        "chapter_index": chapter_index,
                        "world_view": self.world_view,
                        "chapter_outline": self._chapter_outline_for(chapter_index),
                        "summary": chapter.get("summary", ""),
                        "target_length": self._chapter_length,
                        "consistency_rules": self._get_consistency_rules(),
                        "quality_threshold": self._quality_threshold(),
                    })
            except Exception as e:
                self.signals.log_signal.emit(
                    "Pipeline", f"⚠️ 第{chapter_index}章评估异常: {e}")

            if evaluation is None:
                outcome = "error"
            else:
                self.evaluations[chapter_index] = evaluation
                self.signals.evaluation_ready.emit(evaluation)
                if evaluation.get("pass", False):
                    outcome = "passed"
                elif NovelPipeline._only_word_count_hard(evaluation):
                    # 仅字数 hard 硬伤（且 LLM 未挑出非字数问题）：patch 只能局部
                    # 修改、无法改变篇幅，进修订循环只会空转 → 跳过
                    self.signals.log_signal.emit(
                        "Pipeline",
                        f"第{chapter_index}章仅存在字数偏离问题"
                        f"（patch 修订无法修复篇幅），保留当前版本，跳过修订循环")
                    outcome = "word_count_only"
                else:
                    outcome = "revision"

                self.signals.chapter_progress.emit(
                    chapter_index, 100,
                    {"passed": "评估通过", "word_count_only": "字数偏离，跳过修订",
                     "revision": "需修订"}.get(outcome, "评估异常"))

            with state_lock:
                results[position] = (outcome, chapter_index, evaluation)
                done["n"] += 1
                finished = done["n"]

            stage_progress = int((finished / total_to_eval) * 100) if total_to_eval else 100
            self.signals.overall_progress.emit(60 + int(stage_progress * 0.15))

        threads = [
            threading.Thread(target=_eval_worker, args=(i, ch), daemon=True)
            for i, ch in enumerate(chapters_to_eval)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        if self._finalize_pause_if_requested():
            return

        # 顺序汇总（并发完成顺序不等于章节顺序）
        for position in range(total_to_eval):
            chapter = chapters_to_eval[position]
            fallback_index = chapter.get("chapter_index", position + 1)
            outcome, chapter_index, evaluation = results.get(
                position, ("error", fallback_index, None))
            if outcome in ("passed", "word_count_only"):
                passed.append(chapter_index)
            elif outcome == "revision":
                needs_revision.append({
                    "chapter_index": chapter_index,
                    "evaluation": evaluation,
                    "round": 1,
                })

        self.signals.stage_completed.emit("质量评估")
        self.signals.log_signal.emit(
            "Pipeline",
            f"✅ 评估完成：通过 {len(passed)} 章，需修订 {len(needs_revision)} 章"
        )

        if needs_revision:
            self._revision_queue = needs_revision
            self._run_revisions()
        else:
            self._adapt_chapters()


    @staticmethod
    def _fuzzy_find_span(text: str, anchor: str) -> tuple[int, int]:
        """在 text 里忽略空白与全半角标点差异地查找 anchor，返回原文的 (start, end) 切片范围。"""
        full = "，。！？；：“”‘’（）【】《》"
        half = ",.!?;:\"\"''()[]<>"
        trans = str.maketrans(full, half)

        norm_chars: list[str] = []
        orig_indices: list[int] = []
        for idx_ch, ch in enumerate(text):
            if ch.isspace():
                continue
            norm_chars.append(ch.translate(trans))
            orig_indices.append(idx_ch)

        norm_text = "".join(norm_chars)
        norm_anchor = "".join(
            ch.translate(trans) for ch in anchor if not ch.isspace()
        )
        if not norm_anchor:
            return -1, -1

        idx = norm_text.find(norm_anchor)
        if idx == -1:
            return -1, -1

        start = orig_indices[idx]
        end = orig_indices[idx + len(norm_anchor) - 1] + 1
        return start, end

    @staticmethod
    def _fuzzy_find(text: str, anchor: str) -> int:
        """在 text 里忽略空白与全半角标点差异地查找 anchor 起始位置。"""
        start, _ = NovelPipeline._fuzzy_find_span(text, anchor)
        return start

    @staticmethod
    def _apply_patches(content: str, patches: list, chapter_index: int) -> tuple:
        """把 patch 列表应用到 content 上。"""
        applied = []
        failed = []
        log_entries = []
        new_content = content

        for patch in patches:
            anchor = (patch.get("anchor") or "").strip()
            replacement = (patch.get("replacement") or "").strip()
            reason = patch.get("reason", "")
            if not anchor:
                failed.append(patch)
                continue

            pos = new_content.find(anchor)
            if pos != -1:
                start, end = pos, pos + len(anchor)
            else:
                start, end = NovelPipeline._fuzzy_find_span(new_content, anchor)
            if start == -1:
                failed.append(patch)
                continue

            new_content = (new_content[:start] + replacement
                           + new_content[end:])
            applied.append(patch)
            log_entries.append({
                "reason": reason,
                "anchor": anchor[:40],
                "replacement_len": len(replacement),
            })

        return new_content, applied, failed, log_entries

    @staticmethod
    def _has_word_count_hard(evaluation: dict) -> bool:
        """评估结果中是否存在"字数 hard 硬伤"（patch 局部修订无法修复篇幅）。"""
        for i in evaluation.get("rule_issues", []):
            if i.get("severity") == "hard" and i.get("type") == "word_count":
                return True
        return False

    @staticmethod
    def _rule_hard_count(evaluation: dict) -> int:
        """硬校验 hard 问题数。优先用评估阶段记录的计数，旧数据则现算。

        这是修订循环里唯一的**确定性**信号：LLM 打分有 ±0.5 以上的噪声，
        而硬校验的增减是可复现的，因此收敛判断优先看它。
        """
        count = evaluation.get("rule_hard_count")
        if isinstance(count, int):
            return count
        return sum(1 for i in evaluation.get("rule_issues", [])
                   if i.get("severity") == "hard")

    @staticmethod
    def _only_word_count_hard(evaluation: dict) -> bool:
        """是否仅存在字数 hard 硬伤、无其他需修订的问题（应直接跳过修订循环）。

        注意：字数硬伤一旦存在，QualityEvaluatorAgent 会因 hard_count>0 强制
        pass=False，而 patch 修订又无法改变篇幅——进修订循环只会空转轮次。
        因此只要"非字数类问题"为空，就跳过；仅当 LLM 挑出实质性问题时才进
        修订队列（且修订轮内会限制轮数，见 _revise_worker）。
        """
        if not NovelPipeline._has_word_count_hard(evaluation):
            return False
        # 存在非字数的 hard 硬伤（如禁用句式）→ 仍需修订
        for i in evaluation.get("rule_issues", []):
            if i.get("severity") == "hard" and i.get("type") != "word_count":
                return False
        # LLM 提出过非字数类问题 → 仍需修订
        llm_issues = [
            i for i in evaluation.get("issues", [])
            if i.get("source") != "rule_checker"
        ]
        return not llm_issues

    def _apply_revision_result(self, content: str, result: dict,
                               chapter_index: int, round_num: int,
                               issues: list | None = None,
                               highlights: list | None = None) -> tuple:
        """根据 RevisionAgent 输出决定如何更新内容。"""
        if result.get("_fallback_full_rewrite"):
            fallback = result.get("_fallback_content", "")
            if not fallback or len(fallback) < 50:
                self.signals.log_signal.emit(
                    "Pipeline",
                    f"第{chapter_index}章第{round_num}轮：回退内容为空，保留原文")
                return content, [], [], []
            self.signals.log_signal.emit(
                "Pipeline",
                f"第{chapter_index}章第{round_num}轮：模型回退到全文重写")
            return fallback, [], [], []

        patches = result.get("patches", [])
        if not patches:
            if result.get("no_change"):
                self.signals.log_signal.emit(
                    "Pipeline",
                    f"第{chapter_index}章第{round_num}轮：模型判断无需修改")
            return content, [], [], []

        new_content, applied, failed, log_entries = self._apply_patches(
            content, patches, chapter_index)

        total = len(patches)
        success_rate = len(applied) / total if total else 0

        self.signals.log_signal.emit(
            "Pipeline",
            f"第{chapter_index}章第{round_num}轮："
            f"{len(applied)}/{total} patch 命中"
            + (f"，{len(failed)} 失败" if failed else ""))

        if success_rate < 0.5 and total >= 2:
            self.signals.log_signal.emit(
                "Pipeline",
                f"⚠️ 第{chapter_index}章第{round_num}轮 patch 命中率过低"
                f"（{success_rate:.0%}），回退到全文重写")
            fallback_content = self._fallback_full_rewrite(
                content, issues or [], highlights or [],
                chapter_index, round_num)
            return fallback_content, [], [], []

        return new_content, applied, failed, log_entries

    def _fallback_full_rewrite(self, content: str, issues: list,
                               highlights: list, chapter_index: int,
                               round_num: int) -> str:
        """patch 命中率过低时的兜底：让模型整章重写。

        局部锚点几乎全部落空，说明问题不是"某几句要改"，而是需要整体重写
        （节奏、结构类问题尤其如此）——继续发 patch 只会继续落空。
        重写稿仍要过重评，分数退步会被回滚，因此这里可以放心交给模型；
        异常或疑似截断时保守地保留原文。
        """
        if not self.config.get("enable_full_rewrite_fallback", True):
            self.signals.log_signal.emit(
                "Pipeline",
                f"第{chapter_index}章第{round_num}轮：patch 命中率过低，"
                f"全文重写已禁用，保留原文")
            return content

        try:
            agent = RevisionAgent(self.llm)
            agent.log_signal.connect(
                lambda name, msg: self.signals.log_signal.emit(name, msg))
            rewritten = agent.run_rewrite({
                "content": content,
                "issues": issues,
                "highlights": highlights,
                "world_view": self.world_view,
                "chapter_index": chapter_index,
                "current_round": round_num,
            })
        except Exception as e:
            self.signals.log_signal.emit(
                "Pipeline",
                f"⚠️ 第{chapter_index}章第{round_num}轮全文重写失败: {e}，保留原文")
            return content

        # 重写稿明显短于原文 → 很可能是被截断，保留原文更安全
        if not rewritten or len(rewritten) < max(200, len(content) * 0.5):
            self.signals.log_signal.emit(
                "Pipeline",
                f"第{chapter_index}章第{round_num}轮：全文重写返回过短，保留原文")
            return content

        self.signals.log_signal.emit(
            "Pipeline",
            f"第{chapter_index}章第{round_num}轮：已整章重写"
            f"（{len(content)} → {len(rewritten)} 字）")
        return rewritten

    def _run_revisions(self):
        """Step 4: 修订循环（并行：不同章节同时修订，受 concurrency 限制）"""
        if self._finalize_pause_if_requested():
            return
        if not self._revision_queue:
            self._adapt_chapters()
            return

        self.current_stage = "revision"
        self.signals.stage_started.emit("回流修订")
        self.signals.log_signal.emit(
            "Pipeline",
            f"🔄 [4/5] 回流修订Agent 启动（并行 {self.config.get('concurrency', 2)} 路）...")

        max_rounds = self.config.get("max_revision_rounds", 3)
        next_round_queue = []
        queue_lock = threading.Lock()

        # 过滤：跳过缺失章节 / 手动编辑章节
        items = []
        for item in self._revision_queue:
            chapter_index = item["chapter_index"]
            chapter = next((c for c in self.chapters
                            if c.get("chapter_index") == chapter_index), None)
            if not chapter:
                continue
            if chapter.get("manually_edited"):
                self.signals.log_signal.emit(
                    "Pipeline",
                    f"第{chapter_index}章已标记为手动编辑，跳过修订以保留作者修改")
                continue
            items.append((item, chapter))

        if not items:
            self._revision_queue = []
            self.signals.stage_completed.emit("回流修订")
            self.signals.log_signal.emit("Pipeline", "✅ 全部修订完成")
            self.signals.overall_progress.emit(90)
            self._adapt_chapters()
            return

        semaphore = threading.Semaphore(self.config.get("concurrency", 2))

        def _revise_worker(item: dict, chapter: dict):
            """单个章节的一轮修订（修订 + 按需重评），在子线程运行。

            采纳策略遵循"保留最优"：修订稿只有不劣于原稿才留下，分数明显退步
            时回滚到本轮之前的版本——否则修订循环可能越改越差，而且用户看到的
            会是最后一轮（可能最差）的稿子。
            """
            chapter_index = item["chapter_index"]
            evaluation = item["evaluation"]
            round_num = item["round"]
            try:
                with semaphore:
                    self.signals.log_signal.emit(
                        "Pipeline", f"修订第{chapter_index}章（第{round_num}轮）...")

                    # 回滚快照：本轮修订若导致退步，用它还原
                    prev_content = chapter.get("content", "")
                    prev_revision_log = list(chapter.get("revision_log", []))

                    # 版本校验：评估结论必须对应眼前的这版正文。正文若在评估之后
                    # 被改动过（手动编辑、外部改写、异常回滚），旧结论已失效，
                    # 拿它去修订会"对着旧版本改"——锚点必然大面积落空。
                    eval_digest = evaluation.get("content_digest")
                    if eval_digest and \
                            eval_digest != QualityEvaluatorAgent.content_digest(prev_content):
                        self.signals.log_signal.emit(
                            "Pipeline",
                            f"⚠️ 第{chapter_index}章评估结论与当前正文版本不符"
                            f"（正文已被改动），跳过本轮修订，请重跑评估")
                        self.signals.chapter_progress.emit(
                            chapter_index, 100, "评估已过期")
                        return

                    raw_issues = evaluation.get("issues", [])
                    # 字数类问题不参与 patch：局部替换改不了整章篇幅，留在
                    # issues 里只会让模型产出注定落空的锚点，白白消耗 token。
                    issues = [i for i in raw_issues
                              if i.get("type") != "word_count"]
                    dropped = len(raw_issues) - len(issues)
                    if dropped:
                        self.signals.log_signal.emit(
                            "Pipeline",
                            f"第{chapter_index}章：{dropped} 项字数偏离问题不参与"
                            f" patch 修订（需调整目标字数或手动增删篇幅）")
                    if not issues:
                        self.signals.log_signal.emit(
                            "Pipeline",
                            f"第{chapter_index}章：无非字数问题可修订，跳过本轮")
                        self.signals.chapter_progress.emit(
                            chapter_index, 100, "无需修订")
                        return

                    highlights = evaluation.get("highlights", [])
                    previous_patches = chapter.get("revision_log", [])

                    agent = RevisionAgent(self.llm)
                    agent.log_signal.connect(
                        lambda name, msg: self.signals.log_signal.emit(name, msg))

                    result = agent.run({
                        "content": prev_content,
                        "issues": issues,
                        "highlights": highlights,
                        "world_view": self.world_view,
                        "chapter_index": chapter_index,
                        "current_round": round_num,
                        "max_rounds": max_rounds,
                        "previous_patches": previous_patches,
                    })

                    revised_content, applied, failed, log_entries = \
                        self._apply_revision_result(prev_content, result,
                                                    chapter_index, round_num,
                                                    issues, highlights)

                    content_changed = revised_content != prev_content
                    chapter["content"] = revised_content
                    chapter["word_count"] = len(revised_content)
                    chapter["revised"] = content_changed or bool(prev_revision_log)
                    chapter["revision_rounds"] = round_num
                    chapter.setdefault("revision_log", [])
                    chapter["revision_log"].extend(log_entries)

                    result["content"] = revised_content
                    result["applied_count"] = len(applied)
                    result["failed_count"] = len(failed)
                    self.signals.revision_ready.emit(result)

                    if self.project_dir:
                        save_chapter(self.project_dir, chapter_index, chapter)

                    if round_num < max_rounds and result.get("revised", False) and content_changed:
                        eval_agent = QualityEvaluatorAgent(self.llm)
                        new_eval = eval_agent.run({
                            "content": revised_content,
                            "title": chapter.get("title", ""),
                            "chapter_index": chapter_index,
                            "world_view": self.world_view,
                            # 与初评走同一入口，保证两次打分依据一致
                            "chapter_outline": self._chapter_outline_for(chapter_index),
                            "summary": chapter.get("summary", ""),
                            "target_length": self._chapter_length,
                            "consistency_rules": self._get_consistency_rules(),
                            "quality_threshold": self._quality_threshold(),
                        })

                        prev_score = evaluation.get("overall_score", 0)
                        prev_hard = NovelPipeline._rule_hard_count(evaluation)
                        new_score = new_eval.get("overall_score", 0)
                        new_hard = NovelPipeline._rule_hard_count(new_eval)

                        # 重评结果回写，否则最终汇总 / 前端看到的还是修订前的旧分数
                        # （evaluation_ready 只在正式评估阶段发，避免误改 Agent 状态）
                        self.evaluations[chapter_index] = new_eval

                        if new_eval.get("pass", False):
                            self.signals.log_signal.emit(
                                "Pipeline",
                                f"第{chapter_index}章修订后通过！")
                        elif new_score < prev_score - 0.5:
                            # 退步：回滚到修订前版本，保留较优稿
                            chapter["content"] = prev_content
                            chapter["word_count"] = len(prev_content)
                            chapter["revision_log"] = prev_revision_log
                            chapter["revised"] = bool(prev_revision_log)
                            self.evaluations[chapter_index] = evaluation
                            if self.project_dir:
                                save_chapter(self.project_dir, chapter_index, chapter)
                            self.signals.log_signal.emit(
                                "Pipeline",
                                f"⚠️ 第{chapter_index}章修订后分数下降"
                                f"（{prev_score}→{new_score}），已回滚到修订前版本")
                        elif NovelPipeline._has_word_count_hard(new_eval):
                            # 字数硬伤 patch 修不了篇幅，继续只会空转轮次 → 停止
                            self.signals.log_signal.emit(
                                "Pipeline",
                                f"第{chapter_index}章修订后仍存在字数硬伤"
                                f"（patch 无法修复篇幅），停止修订")
                        elif new_hard < prev_hard or new_score > prev_score + 0.5:
                            # 确定性硬伤减少、或分数有实质提升 → 值得再来一轮。
                            # 优先信硬校验：它是确定性的，不像 LLM 打分有噪声。
                            self.signals.log_signal.emit(
                                "Pipeline",
                                f"第{chapter_index}章仍有改进空间"
                                f"（硬伤 {prev_hard}→{new_hard}，分数 {prev_score}→{new_score}），"
                                f"进入下一轮")
                            with queue_lock:
                                next_round_queue.append({
                                    "chapter_index": chapter_index,
                                    "evaluation": new_eval,
                                    "round": round_num + 1
                                })
                        else:
                            self.signals.log_signal.emit(
                                "Pipeline",
                                f"第{chapter_index}章修订后无实质提升"
                                f"（硬伤 {prev_hard}→{new_hard}，分数 {prev_score}→{new_score}），"
                                f"判定收敛，停止修订")
                    elif round_num < max_rounds and result.get("revised", False) and not content_changed:
                        self.signals.log_signal.emit(
                            "Pipeline",
                            f"第{chapter_index}章本轮正文未产生改动，判定收敛，停止修订")
                    elif round_num >= max_rounds:
                        self.signals.log_signal.emit(
                            "Pipeline",
                            f"⚠️ 第{chapter_index}章已达最大修订轮数({max_rounds})，保留当前版本")

                    self.signals.chapter_progress.emit(
                        chapter_index, 100, f"修订完成(R{round_num})")
            except Exception as e:
                self.signals.log_signal.emit(
                    "Pipeline", f"⚠️ 第{chapter_index}章修订异常: {e}")

        threads = [
            threading.Thread(target=_revise_worker, args=(item, chapter), daemon=True)
            for item, chapter in items
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # 修订期间用户可能请求暂停：join 后检查安全边界
        if self._finalize_pause_if_requested():
            return

        self._revision_queue = next_round_queue

        if self._revision_queue:
            self._run_revisions()
        else:
            self.signals.stage_completed.emit("回流修订")
            self.signals.log_signal.emit("Pipeline", "✅ 全部修订完成")
            self.signals.overall_progress.emit(90)
            self._adapt_chapters()

    def _adapt_chapters(self):
        """Step 5: 多平台适配

        适配结果此前只存在内存里：每章一次完整正文的 LLM 调用，跑完就丢，
        导出用的仍是原始章节。现在按章落盘到 exports/adaptations/，并在重跑时
        跳过已适配的章节——续写时也只适配本批新章节，不重复烧旧章的 token。
        """
        if self._finalize_pause_if_requested():
            return
        self.current_stage = "adaptation"
        self.signals.stage_started.emit("多平台适配")

        if not self.config.get("enable_platform_adaptation", True):
            self.signals.log_signal.emit(
                "Pipeline", "📱 多平台适配已在设置中关闭，跳过此阶段")
            self.signals.stage_completed.emit("多平台适配")
            self._finish_pipeline()
            return

        self.signals.log_signal.emit("Pipeline", "📱 [5/5] 多平台适配Agent 启动...")

        # 生成失败的章节没有可适配的正文；续写场景只适配本批新章节。
        targets = [c for c in self.chapters
                   if c.get("status") != "error" and (c.get("content") or "").strip()]
        if getattr(self, "_continuation_new_indices", None):
            targets = [c for c in targets
                       if c.get("chapter_index") in self._continuation_new_indices]

        if not targets:
            self.signals.log_signal.emit("Pipeline", "没有需要适配的章节，跳过")
            self.signals.stage_completed.emit("多平台适配")
            self._finish_pipeline()
            return

        agent = PlatformAdapterAgent(self.llm)
        agent.log_signal.connect(lambda name, msg: self.signals.log_signal.emit(name, msg))

        platform = "通用网文格式"
        adapted_count = 0
        skipped = 0

        for done, chapter in enumerate(targets, start=1):
            if self._finalize_pause_if_requested():
                return
            chapter_index = chapter.get("chapter_index", 0)

            if self.project_dir and adaptation_exists(
                    self.project_dir, chapter_index, platform):
                skipped += 1
                self.signals.log_signal.emit(
                    "Pipeline", f"第{chapter_index}章已适配过，跳过")
                self.signals.overall_progress.emit(90 + int(done / len(targets) * 10))
                continue

            self.signals.log_signal.emit("Pipeline", f"适配第{chapter_index}章...")

            try:
                result = agent.run({
                    "content": chapter.get("content", ""),
                    "title": chapter.get("title", ""),
                    "chapter_index": chapter_index,
                    "platform": platform
                })

                if result.get("error"):
                    self.signals.log_signal.emit(
                        "Pipeline", f"⚠️ 第{chapter_index}章适配失败: {result['error']}")
                else:
                    self.adaptations[chapter_index] = result
                    if self.project_dir:
                        try:
                            path = save_adaptation(
                                self.project_dir, chapter_index, platform, result)
                            self.signals.log_signal.emit(
                                "Pipeline", f"第{chapter_index}章适配稿已保存: {path.name}")
                        except Exception as e:
                            self.signals.log_signal.emit(
                                "Pipeline", f"⚠️ 第{chapter_index}章适配稿保存失败: {e}")
                    self.signals.adaptation_ready.emit(result)
                    adapted_count += 1

            except Exception as e:
                self.signals.log_signal.emit(
                    "Pipeline", f"⚠️ 第{chapter_index}章适配异常: {e}")

            self.signals.overall_progress.emit(90 + int(done / len(targets) * 10))

        if self._finalize_pause_if_requested():
            return

        self.signals.stage_completed.emit("多平台适配")
        self.signals.log_signal.emit(
            "Pipeline",
            f"✅ 适配完成（新适配 {adapted_count} 章"
            + (f"，跳过已完成 {skipped} 章" if skipped else "") + "）")
        self._finish_pipeline()

    def _finish_pipeline(self):
        """流水线完成，汇总结果"""
        self.is_running = False
        self.current_stage = "completed"
        self.signals.overall_progress.emit(100)

        total_words = sum(c.get("word_count", 0) for c in self.chapters)
        total_count = len(self.chapters)

        # 均分只统计本次书稿的章节：self.evaluations 是实例级字典，续写/恢复时
        # 若不清空会把上一部作品的评分算进来（入口处已清，这里再兜一层）。
        current_indices = {c.get("chapter_index") for c in self.chapters}
        scores = [e.get("overall_score", 0)
                  for idx, e in self.evaluations.items()
                  if idx in current_indices]
        avg_score = sum(scores) / len(scores) if scores else 0

        previous_summary = (
            load_project_summary(self.project_dir) if self.project_dir else {})

        is_continuation = bool(getattr(self, "_continuation_new_indices", None))
        batches = list(previous_summary.get("batches") or [])
        if is_continuation:
            # 直接写进本次汇总。此前是先调 update_project_batches 落盘，再用
            # 更早读取的 previous_summary 覆盖整个 summary.json——批次记录写进去
            # 又被立刻抹掉，历史批次从来没真正保存过。
            batches.append({
                "batch_number": self._continuation_batch,
                "guidance": self._continuation_guidance,
                "chapter_range": (f"{self._continuation_new_indices[0]}-"
                                  f"{self._continuation_new_indices[-1]}"),
                "chapter_count": len(self._continuation_new_indices),
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            })

        status = "generating" if is_continuation else "completed"

        summary = {
            **previous_summary,
            "title": self.world_view.get("title", ""),
            "chapter_count": total_count,
            "chapters_count": total_count,
            "total_words": total_words,
            "avg_quality_score": round(avg_score, 1),
            "project_dir": str(self.project_dir) if self.project_dir else "",
            "status": status,
            "completed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "batches": batches,
            **self._cost_summary(),
        }
        # 完成后清掉上次暂停/失败的残留标记，否则项目卡会一直显示"已暂停"
        for stale in ("paused_stage", "paused_at", "failed_stage", "failed_at"):
            summary.pop(stale, None)

        if self.project_dir:
            save_project_summary(self.project_dir, summary)
            try:
                snap = build_timeline_snapshot(self.project_dir)
                save_timeline_snapshot(self.project_dir, snap)
            except Exception:
                pass

        self.signals.log_signal.emit("Pipeline", "🎉 流水线完成！")
        self.signals.log_signal.emit(
            "Pipeline",
            f"📊 统计: {total_count}章 | {total_words:,}字 | 均分{avg_score:.1f}")
        self.signals.pipeline_finished.emit(summary)

    def pause_and_save(self) -> bool:
        """请求在当前安全边界暂停，并把已完成内容落盘。"""
        if not self.is_running:
            return False
        if self._pause_requested:
            return True

        self._pause_requested = True
        self._save_pause_summary(final=False)
        self.signals.log_signal.emit(
            "Pipeline", "已请求暂停：当前模型调用完成后将保存并停止后续步骤")

        if self.current_stage == "chapter_generation" and self._pending_chapter_workers == 0:
            self._finalize_pause_if_requested()
        return True

    def _save_pause_summary(self, final: bool) -> None:
        """把暂停状态合并写入项目摘要，保留原始创作参数。"""
        if not self.project_dir:
            return
        summary = load_project_summary(self.project_dir)

        saved_chapters = (list(self._chapter_results.values())
                          if hasattr(self, "_chapter_results")
                          else self.chapters)
        total_needed = self._chapter_count or summary.get("chapter_count", 0)
        all_chapters_done = len(saved_chapters) >= total_needed > 0
        all_evaluated = all_chapters_done and len(self.evaluations) >= total_needed

        if all_chapters_done and all_evaluated:
            status = "completed"
        else:
            status = "paused"

        summary.update({
            "title": (self.world_view or {}).get("title", summary.get("title", "")),
            "chapter_count": self._chapter_count or summary.get("chapter_count", 0),
            "chapter_length": getattr(self, "_chapter_length", None)
                or summary.get("chapter_length", 3000),
            "status": status,
            "paused_stage": self.current_stage,
            "paused_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        if final:
            summary["chapters_count"] = len(saved_chapters)
            summary["total_words"] = sum(
                chapter.get("word_count", 0) for chapter in saved_chapters)
        summary.update(self._cost_summary())
        save_project_summary(self.project_dir, summary)

    def _enforce_budget_gate(self) -> None:
        """成本门禁：达 80% 告警，达上限请求暂停（进度无损，调高上限可续写）。

        挂在 `_finalize_pause_if_requested` 上，于是所有已有的安全边界都自动
        生效，不必在每个循环里重复插入检查。真正的停止仍由后者按安全边界
        （如章节 worker 未结束、正在审阅）决定时机。
        """
        if self._pause_requested or not getattr(self, "llm", None):
            return
        try:
            status = self.llm.budget_status()
        except Exception:
            return

        limit = status.get("limit_usd") or 0
        if limit <= 0:
            return

        ratio = status.get("ratio", 0.0)
        if ratio >= 0.8 and not self._budget_warned:
            self._budget_warned = True
            self.signals.log_signal.emit(
                "Pipeline",
                f"💰 成本已用 ${status['spent_usd']:.2f} / ${limit:.2f}"
                f"（{ratio:.0%}），接近预算上限")

        if status.get("exceeded"):
            self._pause_requested = True
            self.signals.log_signal.emit(
                "Pipeline",
                f"🛑 成本已达预算上限（${status['spent_usd']:.2f} / ${limit:.2f}），"
                f"自动暂停并保存。在设置中调高上限后可从项目库继续生成")

    def _cost_summary(self) -> dict:
        """当前成本快照，用于回传前端与写入项目摘要。"""
        if not getattr(self, "llm", None):
            return {}
        try:
            status = self.llm.budget_status()
        except Exception:
            return {}
        return {
            "cost_usd": status.get("spent_usd", 0.0),
            "cost_limit_usd": status.get("limit_usd", 0.0),
            "llm_calls": status.get("calls", 0),
            "input_tokens": status.get("input_tokens", 0),
            "output_tokens": status.get("output_tokens", 0),
        }

    def _finalize_pause_if_requested(self) -> bool:
        """在安全边界结束暂停；返回是否已经停止当前流水线。"""
        self._enforce_budget_gate()
        if not self._pause_requested:
            return False
        if getattr(self, "_world_view_reviewing", False):
            return False
        if self.current_stage == "continuation_outline":
            return False
        if self.current_stage == "chapter_generation" and self._pending_chapter_workers > 0:
            return False

        self._save_pause_summary(final=True)
        self.is_running = False
        paused_stage = self.current_stage
        self.current_stage = "paused"
        self.signals.log_signal.emit("Pipeline", "✅ 项目已暂停并保存，可在项目库继续生成")
        saved_chapters = (list(self._chapter_results.values())
                          if hasattr(self, "_chapter_results")
                          else self.chapters)
        self.signals.pipeline_finished.emit({
            "paused": True,
            "title": (self.world_view or {}).get("title", ""),
            "chapters_count": len(saved_chapters),
            "total_words": sum(
                chapter.get("word_count", 0) for chapter in saved_chapters),
            "stage": paused_stage,
            **self._cost_summary(),
        })
        return True

    def _handle_error(self, message: str):
        """处理错误（记录失败阶段供重试用）"""
        self._failed_stage = self.current_stage
        self.is_running = False
        self.signals.stage_error.emit(self.current_stage, message)
        self.signals.log_signal.emit("Pipeline", f"❌ {message}")

        # 把失败写进项目摘要。否则失败的半成品会永远显示"生成中"，
        # 项目库里看不出哪些项目根本没跑完。
        if self.project_dir:
            try:
                summary = load_project_summary(self.project_dir)
                summary.update({
                    "status": "failed",
                    "failed_stage": self.current_stage,
                    "failed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "error": message,
                })
                save_project_summary(self.project_dir, summary)
            except Exception:
                pass

        self.signals.pipeline_finished.emit({"error": message, "stage": self.current_stage})

    def stop(self):
        """停止流水线（尽力而为）

        必须把审阅标志一并清掉：否则用户点"停止"后再点审阅对话框的"确认"，
        confirm_* 里 "not is_running and not reviewing" 的守卫会失效，
        已经停掉的流水线又被推着往前走。
        """
        self.is_running = False
        self.current_stage = "idle"
        self._world_view_reviewing = False
        self._outline_reviewing = False
        self._pending_world_view = None
        self._pending_outline = None
        self._continuation_outline = None
        self._pending_resume_outline = None
        self._pause_requested = False
        self.signals.log_signal.emit("Pipeline", "⏹ 流水线已手动停止")
        self.signals.pipeline_finished.emit({"stopped": True})

    # ===== 阶段重试 =====

    def retry_world_view(self):
        """重新生成世界观（从审阅对话框或错误状态调用）"""
        if not self._last_inspiration:
            self.signals.log_signal.emit("Pipeline", "⚠️ 无法重试：缺少灵感输入")
            return False
        self._pending_world_view = None
        self._world_view_reviewing = False
        self._failed_stage = None
        self.is_running = True
        self.signals.log_signal.emit("Pipeline", "🔄 重新生成世界观...")
        import threading
        self._pipeline_thread = threading.Thread(
            target=self._build_world_view,
            args=(self._last_inspiration, self._last_chapter_count or 5),
            daemon=True,
        )
        self._pipeline_thread.start()
        return True

    def retry_outline(self):
        """重新生成大纲（从审阅对话框或错误状态调用）"""
        if not self.world_view:
            self.signals.log_signal.emit("Pipeline", "⚠️ 无法重试：缺少世界观数据")
            return False
        resume_existing = self._pending_resume_outline
        self._pending_outline = None
        self._outline_reviewing = False
        self._failed_stage = None
        self.is_running = True
        self.signals.log_signal.emit("Pipeline", "🔄 重新生成大纲...")
        import threading
        self._pipeline_thread = threading.Thread(
            target=self._build_outline,
            args=(self.world_view,),
            kwargs={"resume_existing": resume_existing},
            daemon=True,
        )
        self._pipeline_thread.start()
        return True

    def retry_continuation_outline(self):
        """重新生成本批次续写大纲（从续写审阅对话框或错误状态调用）"""
        if not self.project_dir or not self._continuation_guidance:
            self.signals.log_signal.emit("Pipeline", "⚠️ 无法重试续写大纲：缺少续写上下文")
            return False
        self._continuation_outline = None
        self._failed_stage = None
        self.is_running = False
        self.signals.log_signal.emit("Pipeline", "🔄 重新生成续写大纲...")
        self.continue_from_project(
            self.project_dir,
            self._continuation_guidance,
            batch_chapter_count=getattr(self, "_continuation_batch_count", 5),
            chapter_length=getattr(self, "_chapter_length", None),
        )
        return True

    def retry_current_stage(self):
        """重试当前失败的阶段（根据 _failed_stage 路由）"""
        stage = self._failed_stage or self.current_stage
        if stage in ("world_building",):
            return self.retry_world_view()
        elif stage in ("outline_generation",):
            return self.retry_outline()
        elif stage in ("continuation_outline",):
            return self.retry_continuation_outline()
        elif stage in ("chapter_generation",):
            # 章节阶段的失败通常是单章模型调用异常或"世界观缺大纲"。
            # 这里补生成缺失章节即可，不必让用户从头开始。
            return self.retry_chapter_generation()
        elif stage in ("quality_evaluation",):
            # 全部章节失败在 _evaluate_chapters 里报错时，current_stage 已切到 quality_evaluation；
            # 若存在失败/缺失章节，优先补章，否则直接重跑评估。
            has_failed = any(c.get("status") == "error" for c in self.chapters)
            if has_failed or not self.chapters:
                return self.retry_chapter_generation()
            self._failed_stage = None
            self.is_running = True
            new_only = bool(getattr(self, "_continuation_new_indices", None))
            self._pipeline_thread = threading.Thread(
                target=self._evaluate_chapters,
                kwargs={"new_only": new_only},
                daemon=True,
            )
            self._pipeline_thread.start()
            return True
        else:
            self.signals.log_signal.emit(
                "Pipeline", f"⚠️ 阶段 '{stage}' 不支持重试，请重新开始流水线")
            return False

    def retry_chapter_generation(self):
        """补生成缺失/失败的章节（章节生成阶段失败后的重试入口）。"""
        if not self.world_view:
            self.signals.log_signal.emit(
                "Pipeline", "⚠️ 无法重试：缺少世界观数据")
            return False
        if not self.outline:
            # 没有详细大纲时先补大纲，确认后再继续章节生成
            return self.retry_outline()

        self._failed_stage = None
        self.is_running = True
        self.signals.log_signal.emit("Pipeline", "🔄 重试章节生成（仅补缺失章节）...")

        existing = {}
        if self.project_dir:
            existing = {
                index: chapter
                for index, chapter in load_all_chapters_map(self.project_dir).items()
                if chapter.get("status") != "error"
            }

        import threading

        def _worker():
            try:
                self._resume_chapter_generation(existing)
            except Exception as e:
                self._handle_error(f"重试章节生成异常: {e}")

        self._pipeline_thread = threading.Thread(target=_worker, daemon=True)
        self._pipeline_thread.start()
        return True




    @staticmethod
    def _get_chapter_index(chapter: dict, fallback: int = None):
        """读取并标准化章节序号，兼容模型返回的数字字符串。"""
        if not isinstance(chapter, dict):
            return fallback
        value = chapter.get("chapter_index", chapter.get("chapter", fallback))
        try:
            return int(value)
        except (TypeError, ValueError):
            return value if value is not None else fallback

    def _outline_is_complete(self, outline: dict, coarse_outline: list) -> bool:
        """确认详细大纲覆盖所有章节，且每章包含可用的剧情细纲。"""
        if not isinstance(outline, dict) or not isinstance(coarse_outline, list):
            return False
        detailed_chapters = outline.get("chapters")
        if not isinstance(detailed_chapters, list):
            return False

        expected = {
            self._get_chapter_index(chapter, position)
            for position, chapter in enumerate(coarse_outline, start=1)
            if isinstance(chapter, dict)
        }
        detailed = {
            self._get_chapter_index(chapter, position)
            for position, chapter in enumerate(detailed_chapters, start=1)
            if isinstance(chapter, dict)
            and str(chapter.get("plot_detail", "")).strip()
        }
        return bool(expected) and expected.issubset(detailed)

    def _resume_chapter_generation(self, existing: dict):
        """从已保存的大纲继续，只生成尚未落盘的章节。"""
        self.signals.log_signal.emit(
            "Pipeline", f"▶️ _resume_chapter_generation 启动，"
                        f"world_view={'有' if self.world_view else '无'}, "
                        f"outline={'有' if self.outline else '无'}, "
                        f"existing={len(existing)} 章")
        if not self.world_view:
            self._handle_error("缺少世界观数据，无法继续生成章节")
            return
        if not getattr(self, "_chapter_length", None):
            self._chapter_length = self.config.get("default_chapter_length", 3000)
        self._outline_for_chapters = self._outline_for_chapters or self.outline
        coarse_outline = self.world_view.get("chapter_outline", [])
        total_needed = len(coarse_outline)
        outline_chapters = self.outline.get("chapters", []) if self.outline else []
        outline_detail_map = {
            self._get_chapter_index(chapter, position): chapter
            for position, chapter in enumerate(outline_chapters, start=1)
            if isinstance(chapter, dict)
        }

        existing = {
            self._get_chapter_index(chapter, index): chapter
            for index, chapter in existing.items()
            if isinstance(chapter, dict)
        }

        missing = [
            self._get_chapter_index(chapter, position)
            for position, chapter in enumerate(coarse_outline, start=1)
            if self._get_chapter_index(chapter, position) not in existing
        ]

        self.chapters = [existing[index] for index in sorted(existing)]
        self._chapter_count = total_needed
        self._total_chapters = total_needed
        # _gen_chapter_worker / _on_chapter_complete 使用 0 基位置作为缓存键。
        self._chapter_results = {
            index - 1: chapter for index, chapter in existing.items()
            if isinstance(index, int)
        }
        self._chapter_completed_count = len(self._chapter_results)
        self._completed_chapters = self._chapter_completed_count
        self._pending_chapter_workers = len(missing)
        self._chapters_finalized = False
        self._evaluation_started = False

        if not missing:
            self.signals.log_signal.emit(
                "Pipeline", f"✅ 项目全部 {total_needed} 章均已生成，继续后续处理")
            self._chapters_finalized = True
            self._on_all_chapters_complete()
            return

        self.current_stage = "chapter_generation"
        self.signals.stage_started.emit("章节生成")
        self.signals.log_signal.emit(
            "Pipeline",
            f"▶️ 从章节断点继续：已完成 {len(existing)}/{total_needed} 章，"
            f"缺失: {missing}")

        import threading
        self._semaphore = threading.Semaphore(self.config.get("concurrency", 2))
        self._chapter_lock = threading.Lock()

        for position, outline_entry in enumerate(coarse_outline, start=1):
            chapter_index = self._get_chapter_index(outline_entry, position)
            if chapter_index not in missing:
                continue

            previous = existing.get(chapter_index - 1, {})
            outline_chapter = outline_detail_map.get(chapter_index, {})
            input_data = {
                "world_view": self.world_view,
                "chapter_outline": outline_entry,
                "chapter_index": chapter_index,
                "target_length": self._chapter_length,
                "previous_chapter_summary": previous.get("summary", ""),
                "outline_chapter": outline_chapter,
                "outline_context": self._build_outline_context(),
                "character_arcs": (self.outline or {}).get("character_arcs", {}),
            }
            threading.Thread(
                target=self._gen_chapter_worker,
                args=(chapter_index - 1, input_data),
                daemon=True,
            ).start()






    def resume_from_project(self, project_dir):
        """
        从历史项目目录恢复运行：缺大纲先生成大纲，否则只补缺失章节。
        """
        from pathlib import Path as _Path
        project_dir = _Path(project_dir)

        title = project_dir.name
        self.signals.log_signal.emit(
            "Pipeline", f"🔁 恢复项目: {project_dir.name}")

        world_view = load_world_view(project_dir)
        if not world_view or not isinstance(world_view, dict):
            raise RuntimeError("项目 world_view.json 缺失或损坏")

        coarse_outline = world_view.get("chapter_outline", [])
        if not isinstance(coarse_outline, list) or not coarse_outline:
            raise RuntimeError("项目 world_view.json 中没有可用的章节大纲")

        existing = load_all_chapters_map(project_dir)
        outline = load_outline(project_dir)
        project_summary = load_project_summary(project_dir)

        if not self.llm:
            self.initialize()
        self.is_running = True
        self._pause_requested = False
        self.project_dir = project_dir
        self.world_view = world_view
        self.outline = outline
        self._outline_for_chapters = outline or None
        # 清掉上一次运行残留：评分/适配/失败阶段都不应跨项目继承
        self.evaluations = {}
        self.adaptations = {}
        self._failed_stage = None
        self._continuation_new_indices = None
        self._chapters_finalized = False
        self._evaluation_started = False
        saved_length = project_summary.get("chapter_length")
        try:
            self._chapter_length = int(saved_length)
        except (TypeError, ValueError):
            self._chapter_length = self.config.get("default_chapter_length", 3000)

        if not self._outline_is_complete(outline, coarse_outline):
            self.outline = None
            self.signals.log_signal.emit(
                "Pipeline", "▶️ 断点位于大纲生成：未找到完整 outline.json，开始恢复大纲")

            import threading
            self._pipeline_thread = threading.Thread(
                target=self._build_outline,
                args=(world_view,),
                kwargs={"resume_existing": existing},
                daemon=True,
            )
            self._pipeline_thread.start()
            return

        import threading
        def _resume_worker():
            try:
                self._resume_chapter_generation(existing)
            except Exception as e:
                self._handle_error(f"恢复章节生成异常: {e}")
        self._pipeline_thread = threading.Thread(
            target=_resume_worker,
            daemon=True,
        )
        self._pipeline_thread.start()

    def _merge_existing_chapters(self, existing: dict):
        """把已有章节预填进 self.chapters / self._chapter_results，用于续写场景。"""
        merged = {
            index - 1: chapter
            for index, chapter in existing.items()
            if isinstance(index, int)
        }
        self._chapter_results = merged
        self.chapters = [existing[index] for index in sorted(existing)
                         if isinstance(index, int)]
        self._chapter_completed_count = len(existing)
        self._completed_chapters = len(existing)

    def continue_from_project(self, project_dir, guidance: str,
                              batch_chapter_count: int = None,
                              chapter_length: int = None):
        """
        启动续写流程：仅生成"下一批"的新大纲，产出后暂停等待用户审阅。
        """
        from pathlib import Path as _Path
        import threading
        project_dir = _Path(project_dir)

        if not guidance or not guidance.strip():
            raise RuntimeError("续写指引不能为空")

        if self.is_running:
            self.signals.log_signal.emit("Pipeline", "⚠️ 流水线已在运行中")
            return
        if not self.llm:
            self.initialize()

        world_view = load_world_view(project_dir)
        if not world_view:
            raise RuntimeError("项目 world_view.json 缺失或损坏")

        project_summary = load_project_summary(project_dir)
        if batch_chapter_count is None:
            batch_chapter_count = self.config.get("default_chapter_count", 10)
        if chapter_length is None:
            saved_length = project_summary.get("chapter_length")
            try:
                chapter_length = int(saved_length)
            except (TypeError, ValueError):
                chapter_length = self.config.get("default_chapter_length", 3000)

        self.is_running = True
        self._pause_requested = False
        self.project_dir = project_dir
        self.world_view = world_view
        self._chapter_length = chapter_length
        self._continuation_guidance = guidance
        self._continuation_batch_count = batch_chapter_count
        # 上一部作品（或上一次运行）的状态必须清干净：评分不清会把旧书的分数
        # 算进本书均分；大纲不清会让本批章节拿到别的书的角色弧线。
        self.outline = load_outline(project_dir)
        self._outline_for_chapters = None
        self.evaluations = {}
        self.adaptations = {}
        self.chapters = []
        self._chapter_results = {}
        self._chapter_completed_count = 0
        self._completed_chapters = 0
        self._pending_chapter_workers = 0
        self._continuation_new_indices = None
        self._chapters_finalized = False
        self._evaluation_started = False
        self._failed_stage = None

        # 加载遗产包
        legacy = load_legacy_package(project_dir)
        self._continuation_legacy = legacy

        # 加载旧章节
        existing_chapters = load_all_chapters_map(project_dir)
        self._merge_existing_chapters(existing_chapters)

        # 生成批次号
        self._continuation_batch = get_next_batch_number(project_dir)

        self.signals.log_signal.emit(
            "Pipeline", f"🔁 续写项目: {project_dir.name} | 批次: {self._continuation_batch}")

        # 生成续写大纲
        self.current_stage = "continuation_outline"
        self.signals.stage_started.emit("续写大纲生成")
        self.signals.log_signal.emit("Pipeline", "📋 续写大纲生成中...")

        agent = ContinuationOutlineAgent(
            self.llm,
            temperature=self.config.get("outline_temperature", 0.7),
            max_tokens=self.config.get("outline_max_tokens", 8192),
        )
        agent.log_signal.connect(lambda name, msg: self.signals.log_signal.emit(name, msg))

        # 后台线程生成续写大纲，避免同步阻塞 HTTP 请求导致前端超时
        def _generate_outline():
            try:
                batch_outline = agent.run({
                    "legacy_package": legacy,
                    "guidance": guidance,
                    "batch_chapter_count": batch_chapter_count,
                })

                chapters_list = batch_outline.get("chapters") if isinstance(batch_outline, dict) else None
                if not isinstance(batch_outline, dict) or ("error" in batch_outline and not chapters_list):
                    err_msg = (batch_outline.get("error") if isinstance(batch_outline, dict) else "返回格式异常")
                    self._handle_error(f"续写大纲生成失败: {err_msg}")
                    return
                if not isinstance(chapters_list, list) or not chapters_list:
                    self._handle_error("续写大纲未包含任何章节，请重试")
                    return

                # 保存批次大纲
                save_batch_outline(project_dir, self._continuation_batch, batch_outline)
                self._continuation_outline = batch_outline
                self._outline_for_chapters = batch_outline

                # 计算本批章节范围
                batch_start = batch_outline.get("outline_meta", {}).get("chapter_start", 1)
                batch_count = len(chapters_list)
                self._continuation_new_indices = [
                    ch.get("chapter_index", batch_start + idx)
                    for idx, ch in enumerate(chapters_list)
                    if isinstance(ch, dict)
                ]
                self._continuation_old_count = max(batch_start - 1, 0)

                self.signals.continuation_outline_ready.emit(batch_outline)
                self.signals.stage_completed.emit("续写大纲生成")
                self.signals.log_signal.emit(
                    "Pipeline",
                    f"✅ 续写大纲生成完成：第 {batch_start}-{batch_start + batch_count - 1} 章 — 等待用户审阅")
            except Exception as e:
                self._handle_error(f"续写大纲生成异常: {e}")

        self._pipeline_thread = threading.Thread(
            target=_generate_outline, daemon=True)
        self._pipeline_thread.start()

    def _build_continuation_outline_context(self) -> dict:
        """构建供续写章节 agent 使用的大纲上下文"""
        if not self._outline_for_chapters:
            return {"consistency_rules": [], "all_chapters_summary": []}

        rules = self._outline_for_chapters.get("consistency_rules", [])
        all_summary = []
        for ch in self._outline_for_chapters.get("chapters", []):
            all_summary.append({
                "chapter_index": ch.get("chapter_index"),
                "title": ch.get("title", ""),
                "plot_detail": ch.get("plot_detail", ""),
                "foreshadowing": ch.get("foreshadowing", [])
            })

        return {
            "consistency_rules": rules,
            "global_arc": self._outline_for_chapters.get("global_arc", {}),
            "all_chapters_summary": all_summary
        }

    def confirm_world_view(self, reviewed_world_view: dict):
        """
        用户在 WorldViewReviewDialog 审阅确认后调用。返回是否被接受。
        """
        if not self.is_running and not getattr(self, "_world_view_reviewing", False):
            self.signals.log_signal.emit(
                "Pipeline", "⚠️ 流水线已停止，无法确认世界观")
            return False

        self.world_view = reviewed_world_view
        self._pending_world_view = None
        self._world_view_reviewing = False

        if self.project_dir:
            save_world_view(self.project_dir, reviewed_world_view)
            try:
                summary = load_project_summary(self.project_dir)
                summary["title"] = reviewed_world_view.get("title", summary.get("title", ""))
                save_project_summary(self.project_dir, summary)
            except Exception:
                pass

        title = reviewed_world_view.get("title", "")
        self.signals.log_signal.emit(
            "Pipeline", f"▶️ 用户确认世界观《{title}》，启动大纲生成...")

        if self._finalize_pause_if_requested():
            return True
        import threading
        self._pipeline_thread = threading.Thread(
            target=self._build_outline,
            args=(reviewed_world_view,),
            daemon=True,
        )
        self._pipeline_thread.start()
        return True

    def confirm_outline(self, reviewed_outline: dict):
        """
        用户在 OutlineReviewDialog 审阅确认后调用。
        用审阅过的大纲开始章节生成。返回是否被接受。
        """
        if not self.is_running and not getattr(self, "_outline_reviewing", False):
            self.signals.log_signal.emit(
                "Pipeline", "⚠️ 流水线已停止，无法确认大纲")
            return False

        self.outline = reviewed_outline
        # 评估与修订读的是 _outline_for_chapters（优先于 self.outline）。主流程
        # 若不设置，评估会退回世界观阶段的粗大纲——那份只有 title/summary，
        # 会让 rule_checker 的关键事件/出场人物两项检查形同虚设。
        self._outline_for_chapters = reviewed_outline
        self._pending_outline = None
        self._outline_reviewing = False

        # 保存审阅后的大纲
        if self.project_dir:
            import json
            from pathlib import Path
            outline_path = Path(self.project_dir) / "outline.json"
            outline_path.write_text(
                json.dumps(reviewed_outline, ensure_ascii=False, indent=2),
                encoding="utf-8"
            )

        ch_count = len(reviewed_outline.get("chapters", []))
        self.signals.log_signal.emit(
            "Pipeline", f"▶️ 用户确认大纲（{ch_count} 章），开始生成章节...")

        if self._finalize_pause_if_requested():
            return True
        import threading
        if self._pending_resume_outline:
            # 恢复场景：只补缺失章节
            resume_existing = self._pending_resume_outline
            self._pending_resume_outline = None
            self._pipeline_thread = threading.Thread(
                target=self._resume_chapter_generation,
                args=(resume_existing,),
                daemon=True,
            )
        else:
            self._pipeline_thread = threading.Thread(
                target=self._generate_chapters,
                args=(self._chapter_length,),
                daemon=True,
            )
        self._pipeline_thread.start()
        return True

    def confirm_continuation(self, reviewed_outline: dict):
        """
        用户审阅确认后，用审阅过的大纲开始生成章节。返回是否被接受。
        """
        if not self.is_running:
            self.signals.log_signal.emit("Pipeline", "⚠️ 流水线已停止，无法启动章节生成")
            return False

        # 兜底：审阅回传可能丢失 outline_meta（含章节范围），从已落盘的批次大纲恢复，
        # 否则后续 _generate_continuation_chapters 直接下标访问会抛 KeyError
        if not isinstance(reviewed_outline.get("outline_meta"), dict):
            saved = load_batch_outline(self.project_dir, self._continuation_batch)
            if isinstance(saved, dict) and isinstance(saved.get("outline_meta"), dict):
                reviewed_outline["outline_meta"] = saved.get("outline_meta")

        # 磁盘文件可能也被覆盖/损坏，依据已记录的本批章节范围重建
        if not isinstance(reviewed_outline.get("outline_meta"), dict):
            ch_count = len(reviewed_outline.get("chapters", []))
            batch_start = getattr(self, "_continuation_old_count", 0) + 1
            reviewed_outline["outline_meta"] = {
                "chapter_start": batch_start,
                "chapter_end": batch_start + max(ch_count - 1, 0),
                "total_chapters": ch_count,
            }

        self._continuation_outline = reviewed_outline
        self._outline_for_chapters = reviewed_outline
        save_batch_outline(
            self.project_dir, self._continuation_batch, reviewed_outline)

        start_idx = reviewed_outline.get("outline_meta", {}).get("chapter_start", 0)
        end_idx = reviewed_outline.get("outline_meta", {}).get("chapter_end", 0)
        self.signals.log_signal.emit(
            "Pipeline",
            f"▶️ 用户确认续写大纲，开始生成第 {start_idx}-{end_idx} 章...")

        import threading
        def _run_chapters():
            try:
                self._generate_continuation_chapters(reviewed_outline)
            except Exception as e:
                self._handle_error(f"续写章节生成异常: {e}")
        self._pipeline_thread = threading.Thread(
            target=_run_chapters, daemon=True)
        self._pipeline_thread.start()
        return True

    def _generate_continuation_chapters(self, outline: dict):
        """用审阅后的续写大纲并行生成章节。"""
        self.current_stage = "chapter_generation"
        # 本批大纲是本章节的唯一依据：评估（_chapter_outline_for）、重评与
        # 角色弧线都读 _outline_for_chapters，在这里显式钉住，避免依赖调用方。
        self._outline_for_chapters = outline
        self.signals.stage_started.emit("章节生成")

        meta = outline.get("outline_meta") or {}
        chapters_list = [ch for ch in (outline.get("chapters") or []) if isinstance(ch, dict)]
        if not chapters_list:
            self._handle_error("续写大纲中没有可生成的章节，请重新生成续写大纲")
            return
        batch_start = meta.get("chapter_start") or chapters_list[0].get("chapter_index", 1)
        chapter_count = len(chapters_list)
        existing_count = max(batch_start - 1, 0)

        self.signals.log_signal.emit(
            "Pipeline",
            f"✍️ [续写] 并行生成第 {batch_start}-{batch_start + chapter_count - 1} 章...")

        outline_context = self._build_continuation_outline_context()
        outline_detail_map = {
            ch.get("chapter_index"): ch
            for ch in chapters_list
        }

        existing_chapters = load_all_chapters_map(self.project_dir)
        self._merge_existing_chapters(existing_chapters)
        existing_count = len([i for i in existing_chapters if isinstance(i, int)])
        self._continuation_old_count = existing_count
        self._continuation_new_indices = [
            ch.get("chapter_index", batch_start + i)
            for i, ch in enumerate(chapters_list)
        ]

        import threading
        concurrency = self.config.get("concurrency", 3)
        self._semaphore = threading.Semaphore(concurrency)
        self._chapter_lock = threading.Lock()
        # 进度与章数按**全书**算：旧章节已经在内存里，若只看本批章数，
        # 完成第一章时进度就会冲到 200% 以上、日志显示 "11/5"。
        self._total_chapters = existing_count + chapter_count
        self._chapter_count = existing_count + chapter_count
        self._pending_chapter_workers = chapter_count
        self._chapter_completed_count = existing_count
        self._completed_chapters = existing_count
        self._chapters_finalized = False
        self._evaluation_started = False

        active_outline = self._active_outline() or outline
        character_arcs = active_outline.get("character_arcs", {}) or {}

        for i, outline_entry in enumerate(chapters_list):
            chapter_index = outline_entry.get("chapter_index", batch_start + i)

            prev_summary = ""
            prev_detail = outline_detail_map.get(chapter_index - 1, {})
            prev_summary = (prev_detail.get("plot_detail")
                            or prev_detail.get("summary", ""))
            if not prev_summary:
                # _chapter_results 的键是 0 基缓存键（章号 - 1），上一章即 chapter_index - 2
                prev_chapter = self._chapter_results.get(chapter_index - 2, {})
                prev_summary = prev_chapter.get("summary", "")
            if not prev_summary and existing_count > 0:
                legacy_recent = self._continuation_legacy.get(
                    "recent_chapters", []) if self._continuation_legacy else []
                if legacy_recent:
                    prev_summary = legacy_recent[-1].get("summary", "")

            outline_ch = outline_detail_map.get(chapter_index, outline_entry)

            input_data = {
                "world_view": self.world_view,
                "chapter_outline": outline_entry,
                "chapter_index": chapter_index,
                "target_length": self._chapter_length,
                "previous_chapter_summary": prev_summary,
                "outline_chapter": outline_ch,
                "outline_context": outline_context,
                # 用本批大纲的弧线（含本批追加的轨迹点）；self.outline 是全书
                # 旧大纲，续写入口没加载它时会退化成空，甚至会串到上一部作品。
                "character_arcs": character_arcs,
            }
            threading.Thread(
                target=self._gen_chapter_worker,
                # 缓存键必须用**全书 0 基章号**：用批次内下标 i 会覆盖旧章节的键，
                # 导致内存中的章节表缺章、统计与适配对象全错。
                args=(chapter_index - 1, input_data),
                daemon=True,
            ).start()

    def get_status(self) -> dict:
        """获取当前流水线状态（供 Web 面板轮询 / 前端重连回填）"""
        continuation_pending = (
            getattr(self, "_continuation_outline", None)
            if self.current_stage == "continuation_outline" else None
        )
        return {
            "is_running": self.is_running,
            "current_stage": self.current_stage,
            "failed_stage": self._failed_stage,
            "total_chapters": self._chapter_count,
            "completed_chapters": self._completed_chapters,
            "world_view": self.world_view,
            "outline": self.outline,
            "chapters": self.chapters,
            "evaluations": {str(k): v for k, v in self.evaluations.items()},
            "adaptations_count": len(self.adaptations),
            "project_dir": str(self.project_dir) if self.project_dir else None,
            # 审阅中/待审阅内容。前端刷新、SSE 断线重连后靠它把对话框恢复出来，
            # 否则流水线会一直停在"等待审阅"，而界面再也不知道在等什么。
            "reviewing": {
                "world": bool(getattr(self, "_world_view_reviewing", False)),
                "outline": bool(getattr(self, "_outline_reviewing", False)),
                "continuation": bool(continuation_pending),
            },
            "pending": {
                "world": getattr(self, "_pending_world_view", None),
                "outline": getattr(self, "_pending_outline", None),
                "continuation": continuation_pending,
            },
        }

    def export_txt(self, output_path: str) -> bool:
        """导出txt"""
        if self.project_dir:
            return export_to_txt(self.project_dir, output_path)
        return False

    def export_markdown(self, output_path: str) -> bool:
        """导出Markdown"""
        if self.project_dir:
            return export_to_markdown(self.project_dir, output_path)
        return False
