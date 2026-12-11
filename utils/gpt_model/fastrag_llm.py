# -*- coding: UTF-8 -*-
"""
fastrag：fastrag 知识库 HTTP 通道（基础功能版块 2026-10-22 批次）

契约锚定（native CEO F7）：POST {base}/query {"question": ...} → {"answer": ...}
与 realface/fastrag/api_client.py 当前版本形态一致（2026-10-22 快照；该文件为
上游副本区源码，本模块不 import 之——契约漂移时人工核对此处注释）。

失败语义（spec R2-2 方案 a）：连接拒绝/超时/非 200/解析失败均为失败→上层托底；
不设独立 health 探测（连接拒绝即时失败，启动警告仅看 fastrag.enable 配置开关）。
失败 log 按 agent-ready 契约（DX CAP6-1/2/3）：单行含失败类别+实际 host:port+
超时阈值+fix 指引，稳定前缀 LLM_FALLBACK 便于 grep；非预期异常附紧凑 traceback。
"""
import asyncio
import json
import threading
import traceback

from utils.base import logger

DEFAULT_FASTRAG_HOST = "localhost"   # DX medium：读 config fastrag.host，跨机部署可改
_QUERY_TIMEOUT = 60                  # 秒，对齐 custom_llm


def _get_aiohttp():
    """惰性加载 aiohttp（对齐 custom_llm 模式，配置迁移路径不拉 HTTP 栈）。"""
    import aiohttp
    return aiohttp


class Fastrag_LLM:
    """fastrag 知识库 LLM 通道（接口对齐 Custom_LLM.get_resp_sync(data_json)）。"""

    def __init__(self, data, config_obj=None):
        """2026-11-17 热切机制批次：fastrag host/port 改每请求现读。

        - data：启动快照（fastrag 节 dict）——作回退基线（旧签名兼容）；
        - config_obj：共享 Config 实例——chat_handler 注入，host/port 修改
          运行中下次请求生效（无状态 HTTP 每请求独立 session，无需重建）。
        """
        cfg = data if isinstance(data, dict) else {}
        self.config_data = cfg
        self._config_obj = config_obj
        # 构造时解析一次作快照字段（日志/兼容展示用）；请求端点经 _query_urls()
        # 现读——host/port 热切
        self.host = str(cfg.get("host") or DEFAULT_FASTRAG_HOST).strip() or DEFAULT_FASTRAG_HOST
        self.port = cfg.get("port") or 11420
        base = f"http://{self.host}:{self.port}"
        # ENG E-8：host 限定 http(s) 形态（默认 http://localhost:{port}）
        self.query_url = base + "/query"
        self.query_url_stream = base + "/query_stream"
        # 多轮对话历史（2026-11-20 整合对齐批次）：对齐上游 api_client.LiveStreamBot
        # 契约——[{"role": "user"/"assistant", "content": str, "references": [str]?}]，
        # assistant 条目携带上一轮 references（追问指代消解靠「来源」随 history 回传）。
        # 仅弹幕链路（data 无非空 system_role）参与：动态文案改写与弹幕上下文隔离。
        self.history: list = []
        self.history_max_rounds = 1  # 与上游 LiveStreamBot 默认一致
        self._history_lock = threading.Lock()

    def _is_dynamic_copy(self, data) -> bool:
        """动态文案链路判定：data 带非空 system_role 即改写请求（不参与弹幕历史）。"""
        return (isinstance(data, dict)
                and bool(str(data.get("system_role") or "").strip()))

    def _record_history(self, question: str, answer: str, references=None):
        """记录一轮完整对话（弹幕链路，调用方保证已成功）；裁剪保留最近 N 轮。"""
        with self._history_lock:
            self.history.append({"role": "user", "content": question})
            entry = {"role": "assistant", "content": answer}
            if references:
                entry["references"] = list(references)[:1]  # 对齐 LiveStreamBot：refs[:1]
            self.history.append(entry)
            keep = self.history_max_rounds * 2
            if len(self.history) > keep:
                self.history = self.history[-keep:]

    def _live_section(self) -> dict:
        """fastrag 节现读（2026-11-17 热切机制批次）：共享 Config 内存视图优先，
        回退构造快照。"""
        if self._config_obj is not None:
            try:
                section = self._config_obj.get("fastrag")
                if isinstance(section, dict):
                    return section
            except Exception:
                pass
        return self.config_data

    def _query_urls(self):
        """现读 host/port 重建查询端点 (query_url, query_url_stream)。"""
        cfg = self._live_section()
        host = str(cfg.get("host") or DEFAULT_FASTRAG_HOST).strip() or DEFAULT_FASTRAG_HOST
        try:
            port = cfg.get("port") or 11420
        except Exception:
            port = 11420
        base = f"http://{host}:{port}"
        return base + "/query", base + "/query_stream", f"{host}:{port}"

    def _build_prompt(self, data):
        """对齐 Custom_LLM：兼容 {"prompt": ...} 与运行时弹幕数据 {"content": ...}。"""
        if isinstance(data, dict):
            return str(data.get("prompt") or data.get("content") or "")
        return str(data or "")

    def _build_payload(self, data):
        """构建 /query 请求载荷：question + 可选 system_role。

        2026-10-30 动态文案审查批次：data 可携带 system_role 键（任务书
        「提示词转换」语义——fastrag 的 system_role 人设提示词替换），非空时
        随载荷下发由服务端做请求级人设替换；弹幕/语音路径不传该键，行为不变。
        """
        payload = {"question": self._build_prompt(data)}
        if isinstance(data, dict):
            system_role = str(data.get("system_role") or "").strip()
            if system_role:
                payload["system_role"] = system_role
            elif self.history:
                # 弹幕链路（2026-11-20 整合对齐批次）：随请求回传多轮历史——
                # 追问指代消解（上游引擎按「对话历史」+assistant「来源」做池合并）
                payload["history"] = list(self.history)
        return payload

    async def get_resp(self, data):
        """异步查询 fastrag /query 并返回文本回答。

        Args:
            data (dict): {"prompt": ...} 或运行时弹幕数据 {"content": ...}

        Returns:
            str | None: 知识库回答文本；失败返回 None（上层按失败→托底处理）
        """
        aiohttp = _get_aiohttp()
        payload = self._build_payload(data)
        # 2026-11-17 热切机制批次：host/port 每请求现读
        query_url, _, host_port = self._query_urls()
        try:
            client_timeout = aiohttp.ClientTimeout(total=_QUERY_TIMEOUT)
            async with aiohttp.ClientSession(timeout=client_timeout) as session:
                async with session.post(query_url, json=payload) as response:
                    status = response.status
                    text = await response.text()
                    if status != 200:
                        logger.error(
                            f"LLM_FALLBACK fastrag /query 失败(非200, HTTP {status}, "
                            f"{host_port}, 超时{_QUERY_TIMEOUT}s)；"
                            f"请确认 fastrag.enable=true 且服务已启动、核对 fastrag.port，"
                            f"或将 chat_type 改为 custom_llm/local_qa")
                        return None
                    try:
                        resp = json.loads(text)
                        answer = resp.get("answer")
                        if answer is None:
                            logger.error(
                                f"LLM_FALLBACK fastrag /query 失败(解析失败: 无 answer 字段, "
                                f"{host_port})；请核对 fastrag 服务版本与契约"
                                f"（realface/fastrag/api_client.py）")
                            return None
                        # 弹幕链路成功后记录本轮（2026-11-20 整合对齐批次）：
                        # question=发送原文；references 供下一轮 history「来源」携带
                        if not self._is_dynamic_copy(data):
                            self._record_history(payload["question"], str(answer),
                                                 resp.get("references"))
                        return str(answer)
                    except (json.JSONDecodeError, TypeError) as e:
                        logger.error(
                            f"LLM_FALLBACK fastrag /query 失败(解析失败: {type(e).__name__}, "
                            f"{host_port})；请核对 fastrag 服务版本与契约"
                            f"（realface/fastrag/api_client.py）")
                        return None
        except asyncio.TimeoutError:
            logger.error(
                f"LLM_FALLBACK fastrag /query 失败(超时 {_QUERY_TIMEOUT}s, {host_port})；"
                f"请确认 fastrag 服务已启动且未挂起，或将 chat_type 改为 custom_llm/local_qa")
            return None
        except aiohttp.ClientError as e:
            logger.error(
                f"LLM_FALLBACK fastrag /query 失败(连接拒绝: {type(e).__name__}, {host_port})；"
                f"请确认 fastrag.enable=true 且服务已启动、"
                f"核对 fastrag.port（WebUI 知识库页），或将 chat_type 改为 custom_llm/local_qa")
            return None
        except Exception as e:
            # 非预期异常（代码缺陷而非服务故障）附紧凑 traceback 再降级——防缺陷伪装成服务故障
            logger.error(
                f"LLM_FALLBACK fastrag /query 非预期异常({type(e).__name__}: {e})——"
                f"附 traceback 降级托底；fix=按 traceback 定位代码缺陷")
            logger.error(traceback.format_exc(limit=8))
            return None

    async def stream_resp(self, data, timeout=60):
        """流式请求 fastrag /query_stream，逐段产出文本增量。

        SSE 帧协议（server.py 同批补丁）：data: {"delta": "..."} 增量帧；
        {"done": true} 纯终止帧（不产出——Eng A2 防终帧文本重复播报）；
        {"error": "..."} 错误帧→抛异常。契约对齐 Custom_LLM.stream_resp：
        逐段 yield 文本增量；与 custom_llm 的差异=失败显式抛异常（计划 T3-③
        裁决），由调用方（chat_handler.llm_stream_reply）回退全文链路。

        Args:
            data (dict): {"prompt": ...} 或运行时弹幕数据 {"content": ...}
            timeout (int): 超时秒数

        Yields:
            str: 文本增量（可能为空串，调用方跳过）

        Raises:
            Exception: 非 200/网络/错误帧/零产出——调用方按流式失败回退全文链
        """
        aiohttp = _get_aiohttp()
        payload = self._build_payload(data)
        question = payload["question"]  # 提前捕获（循环内 payload 变量被复用为帧文本）
        # 2026-11-17 热切机制批次：host/port 每请求现读
        _, query_url_stream, host_port = self._query_urls()
        try:
            client_timeout = aiohttp.ClientTimeout(total=timeout)
            async with aiohttp.ClientSession(timeout=client_timeout) as session:
                async with session.post(
                        query_url_stream, json=payload) as response:
                    if response.status != 200:
                        raise RuntimeError(
                            f"fastrag /query_stream HTTP {response.status}（{host_port}）")
                    buffer = ""
                    _done_refs = None
                    async for raw in response.content:
                        line = raw.decode("utf-8", errors="replace").strip()
                        if not line.startswith("data:"):
                            continue  # SSE 注释/空行跳过
                        payload = line[5:].strip()
                        if not payload:
                            continue
                        try:
                            frame = json.loads(payload)
                        except (json.JSONDecodeError, TypeError):
                            continue  # 畸形帧跳过（对齐 custom_llm 容错）
                        if frame.get("done"):
                            # 终帧（2026-11-20 起携带 references——kb 路由时非空，
                            # chat 路由为空列表）：捕获供历史「来源」携带
                            _done_refs = frame.get("references")
                            break  # 纯终止帧：不产出任何文本（Eng A2）
                        err = frame.get("error")
                        if err:
                            raise RuntimeError(f"fastrag 流式错误帧: {err}")
                        delta = frame.get("delta")
                        if delta:
                            buffer += delta
                            yield delta
                    if not buffer:
                        # 零产出（服务端未产出任何 delta）——按流式失败回退
                        raise RuntimeError("fastrag 流式零产出")
                    # 弹幕链路流式成功后记录本轮（2026-11-20 整合对齐批次）：
                    # question=发送原文；终帧 references 供下一轮 history「来源」携带。
                    # 流中途失败不记录——回退全文链 get_resp 成功后由其记录，防重复
                    if not self._is_dynamic_copy(data):
                        self._record_history(question, buffer, _done_refs)
        except asyncio.TimeoutError:
            logger.error(
                f"LLM_FALLBACK fastrag /query_stream 超时 {timeout}s（{host_port}）；"
                f"回退全文链路")
            raise
        except Exception as e:
            logger.error(
                f"LLM_FALLBACK fastrag /query_stream 失败({type(e).__name__}: {e})；回退全文链路")
            raise

    def stream_resp_sync(self, data):
        """stream_resp 的同步生成器桥（契约对齐 Custom_LLM.stream_resp_sync）。

        独立线程跑 asyncio.run（绕开主线程事件循环占用），生成器耗尽/异常时
        终止；上游异常原样抛出（调用方按流式失败处理）。
        """
        import queue
        import threading
        q = queue.Queue()
        _DONE = object()

        def _run():
            async def _pump():
                try:
                    async for delta in self.stream_resp(data):
                        q.put(delta)
                except Exception as e:
                    q.put(e)
                finally:
                    q.put(_DONE)
            asyncio.run(_pump())

        threading.Thread(target=_run, name="fastrag-stream-pump", daemon=True).start()
        while True:
            item = q.get()
            if item is _DONE:
                return
            if isinstance(item, Exception):
                raise item
            yield item

    def get_resp_sync(self, data):
        """同步版本（对齐 Custom_LLM.get_resp_sync，向后兼容）。"""
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor() as pool:
                    future = pool.submit(asyncio.run, self.get_resp(data))
                    return future.result()
            else:
                return loop.run_until_complete(self.get_resp(data))
        except RuntimeError:
            return asyncio.run(self.get_resp(data))
