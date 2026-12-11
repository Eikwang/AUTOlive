"""
音频处理模块
提供录音、音频监听、音频播放等功能
"""

import threading
import time
import wave
from typing import List, Optional, Tuple

import numpy as np
import pyaudio

from utils.my_log import logger
from utils.config import Config
from utils.my_handle import My_handle
import utils.my_global as my_global


class AudioProcessor:
    """音频处理器类"""
    
    def __init__(self, config: Config, my_handle: Optional[My_handle] = None):
        """
        初始化音频处理器
        
        Args:
            config: 配置对象
            my_handle: 处理器对象
        """
        self.config = config
        self.my_handle = my_handle
        self.is_recording = False
        self.recording_thread = None
        self.last_recording_path = ""  # T10：最近一次录音产物（ASR 输入）
        
        # 音频参数
        self.chunk = 1024
        self.format = pyaudio.paInt16
        self.channels = 1
        self.rate = 44100
        
        logger.info("音频处理器初始化完成")
    
    def record_audio(self, output_path: str = "out/record.wav",
                     on_chunk=None) -> str:
        """录音（标志式：is_recording=True 期间采集，stop_recording() 停止）。

        T10 语音对话链接通（2026-10-24）重构：上游残留为「按住 Shift 键
        死循环」模型，与 input_handler 的单击 trigger_key 开始/stop_trigger_key
        停止交互模型（talk 配置面）错配——改由 is_recording 标志控制采集，
        start_recording_thread 置位启动、stop_recording 复位收束，返回 wav
        路径供 ASR 段消费。

        流式识别（2026-10-25 方案A）：on_chunk 回调在采集循环内逐 chunk
        回传 PCM（int16 LE），供 StreamingAsrSession.feed 边说边转写；
        采样率对齐 talk.RATE（16k——FunASR 流式要求，免重采样）。

        Args:
            output_path: 录音产物路径
            on_chunk: 可选回调 on_chunk(bytes)，每读一帧调用（流式喂入）

        Returns:
            str: 录音文件路径；录音过短/异常返回 ""（调用方跳过 ASR）。
        """
        import keyboard

        pressdown_num = 0
        p = pyaudio.PyAudio()
        try:
            device_index = int(self.config.get("talk", "device_index"))
        except (TypeError, ValueError):
            device_index = None
        try:
            rate = int(self.config.get("talk", "RATE"))
        except (TypeError, ValueError):
            rate = self.rate
        # CHANNELS 与 audio_listen 同源（talk.CHANNELS 配置，默认 1 单声道）
        try:
            channels = int(self.config.get("talk", "CHANNELS"))
        except (TypeError, ValueError):
            channels = self.channels
        try:
            stream = p.open(
                format=self.format,
                channels=channels,
                rate=rate,
                input=True,
                frames_per_buffer=self.chunk,
                input_device_index=device_index,
            )
        except Exception as e:
            logger.error(f"[t10] 麦克风打开失败（device_index={device_index}）：{e}")
            p.terminate()
            return ""

        frames = []
        logger.info("[t10] Recording...")
        try:
            while self.is_recording:
                data = stream.read(self.chunk, exception_on_overflow=False)
                frames.append(data)
                if on_chunk:
                    on_chunk(data)
                pressdown_num += 1
        finally:
            stream.stop_stream()
            stream.close()
            p.terminate()

        logger.info("[t10] Stopped recording.")

        # 最短录音守卫（上游 pressdown_num>=5 语义等价：约 5 帧×1024/44100≈0.12s）
        if pressdown_num < 5:
            logger.info("[t10] 录音时间过短，忽略本次")
            return ""

        wf = wave.open(output_path, "wb")
        wf.setnchannels(channels)
        wf.setsampwidth(p.get_sample_size(self.format))
        wf.setframerate(rate)
        wf.writeframes(b"".join(frames))
        wf.close()

        self.last_recording_path = output_path
        return output_path

    def frames_to_wav(self, frames: List[bytes],
                      output_path: str = "out/record_vad.wav",
                      rate: Optional[int] = None) -> str:
        """VAD 帧列表 → wav 文件（do_listen_and_comment 连续模式的 ASR 输入）。

        rate 须与采集流实际采样率一致（audio_listen 按 talk.RATE 开流）——
        2026-10-25 修复：此前恒写 self.rate=44100 头，16k 数据配 44.1k 头
        导致连续模式 wav 变速失真。
        """
        if rate is None:
            rate = self.rate
        p = pyaudio.PyAudio()
        wf = wave.open(output_path, "wb")
        wf.setnchannels(self.channels)
        wf.setsampwidth(p.get_sample_size(self.format))
        wf.setframerate(int(rate))
        wf.writeframes(b"".join(frames))
        wf.close()
        p.terminate()
        return output_path

    def audio_listen(self, volume_threshold: float = 800.0,
                    silence_threshold: int = 15, on_chunk=None) -> List[bytes]:
        """
        音频监听功能（自动检测语音活动）

        Args:
            volume_threshold: 音量阈值
            silence_threshold: 沉默阈值
            on_chunk: 可选回调 on_chunk(bytes)，采集到语音帧时逐帧调用
                （流式识别喂入——边说边转写，2026-10-25 方案A）

        Returns:
            List[bytes]: 录制的音频帧
        """
        audio = pyaudio.PyAudio()

        # 设置音频参数（2026-10-30 聊天审查批次：容错解析——device_index 空/
        # 无效时不炸录音线程，input_device_index=None 回落系统默认输入设备
        # （即第一个麦克风设备，任务书语义）；CHANNELS/RATE 与手动录音链
        # （record_with_stream）同源 int() 解析，UI 字符串值安全）
        try:
            channels = int(self.config.get("talk", "CHANNELS"))
        except (TypeError, ValueError):
            channels = self.channels
        try:
            rate = int(self.config.get("talk", "RATE"))
        except (TypeError, ValueError):
            rate = self.rate
        try:
            device_index = int(self.config.get("talk", "device_index"))
        except (TypeError, ValueError):
            device_index = None  # pyaudio None=系统默认输入设备

        stream = audio.open(
            format=self.format,
            channels=channels,
            rate=rate,
            input=True,
            frames_per_buffer=self.chunk,
            input_device_index=device_index,
        )
        
        frames = []  # 存储录制的音频帧
        is_speaking = False  # 是否在说话
        silent_count = 0  # 沉默计数
        speaking_flag = False  # 录入标志位
        
        logger.info("[即将开始录音……]")
        
        while True:
            # 播放中不录音（2026-10-30 聊天审查批次重构）：
            # - 判断逻辑改为「待播放音频列表为 0」才进行录音检测（任务书裁决，
            #   is_audio_queue_empty 位2=待播放队列空）；等待期固定 0.1s 轮询，
            #   no_recording_during_playback_sleep_interval 参数随检测间隔机制
            #   一并退役（登记于 docs/参数生效语义矩阵.md）。
            # - 连续对话开启时本守卫让位：用户可在 AI 回答-合成-播放期间再次
            #   对话（最新优先舍弃由 conversation_manager/queue_manager 承接，
            #   D-22）；连续对话关闭时守卫照常生效。
            if (self.config.get("talk", "no_recording_during_playback")
                    and not self.config.get("talk", "continuous_talk")):
                if not (self.my_handle.is_audio_queue_empty() & 2):
                    time.sleep(0.1)
                    continue
            
            # 读取音频数据
            data = stream.read(self.chunk)
            audio_data = np.frombuffer(data, dtype=np.short)
            max_dB = np.max(audio_data)
            
            if max_dB > volume_threshold:
                is_speaking = True
                silent_count = 0
            elif is_speaking is True:
                silent_count += 1
            
            if is_speaking is True:
                frames.append(data)
                if on_chunk:
                    on_chunk(data)
                if speaking_flag is False:
                    logger.info("[录入中……]")
                    speaking_flag = True
            
            if silent_count >= silence_threshold:
                break
        
        logger.info("[语音录入完成]")
        
        # 关闭音频流
        stream.stop_stream()
        stream.close()
        audio.terminate()
        
        return frames
    
    def start_recording_thread(self, callback=None, on_chunk=None):
        """
        启动录音线程

        Args:
            callback: 录音完成后的回调函数
            on_chunk: 采集循环逐帧回调（流式识别喂入，透传 record_audio）
        """
        if self.is_recording:
            logger.warning("录音已在进行中")
            return

        def recording_task():
            self.is_recording = True
            try:
                wav_path = self.record_audio(on_chunk=on_chunk)
                if callback:
                    callback(wav_path)
            except Exception as e:
                logger.error(f"录音失败: {e}")
                if callback:
                    callback("")
            finally:
                self.is_recording = False
        
        self.recording_thread = threading.Thread(target=recording_task, daemon=True)
        self.recording_thread.start()
        logger.info("录音线程已启动")
    
    def stop_recording(self):
        """停止录音"""
        self.is_recording = False
        logger.info("录音已停止")
    
    def clear_audio_queues(self, message_queue: bool = True, 
                          voice_tmp_path_queue: bool = True, 
                          stop_audio_play: bool = True):
        """
        清空音频队列或停止播放
        
        Args:
            message_queue: 是否清空待合成消息队列
            voice_tmp_path_queue: 是否清空待播放音频队列
            stop_audio_play: 是否停止音频播放
        """
        if self.my_handle is None:
            logger.error("处理器未初始化，无法清空队列")
            return
        
        if message_queue:
            ret = self.my_handle.clear_queue("message_queue")
            if ret:
                logger.info("清空待合成消息队列成功！")
            else:
                logger.error("清空待合成消息队列失败！")
        
        if voice_tmp_path_queue:
            ret = self.my_handle.clear_queue("voice_tmp_path_queue")
            if ret:
                logger.info("清空待播放音频队列成功！")
            else:
                logger.error("清空待播放音频队列失败！")
        
        if stop_audio_play:
            # 2026-10-30 审查批次：stop_audio("pygame",...) 链随 pygame 播放分支
            # 退役——本地播放统一 builtin，清队后打断当前流；RealFace 激活时
            # 2026-11-16 批次改为推送静音 flush（服务端替换语义）→ 数字人闭嘴
            self.my_handle.audio.stop_current_audio()
    
    def get_audio_devices(self) -> List[dict]:
        """
        获取可用的音频设备列表
        
        Returns:
            List[dict]: 音频设备信息列表
        """
        audio = pyaudio.PyAudio()
        devices = []
        
        for i in range(audio.get_device_count()):
            device_info = audio.get_device_info_by_index(i)
            devices.append({
                "index": i,
                "name": device_info["name"],
                "channels": device_info["maxInputChannels"],
                "sample_rate": device_info["defaultSampleRate"],
            })
        
        audio.terminate()
        return devices
    
    def test_audio_device(self, device_index: int, duration: float = 2.0) -> bool:
        """
        测试音频设备
        
        Args:
            device_index: 设备索引
            duration: 测试时长（秒）
            
        Returns:
            bool: 设备是否可用
        """
        try:
            audio = pyaudio.PyAudio()
            stream = audio.open(
                format=self.format,
                channels=self.channels,
                rate=self.rate,
                input=True,
                frames_per_buffer=self.chunk,
                input_device_index=device_index,
            )
            
            # 读取一小段音频数据
            data = stream.read(int(self.rate * duration))
            audio_data = np.frombuffer(data, dtype=np.short)
            
            stream.stop_stream()
            stream.close()
            audio.terminate()
            
            # 检查是否有有效音频数据
            if np.max(np.abs(audio_data)) > 0:
                return True
            return False
            
        except Exception as e:
            logger.error(f"测试音频设备失败: {e}")
            return False


# 创建全局实例（可选）
_audio_processor_instance = None


def get_audio_processor(config: Config = None, my_handle: My_handle = None) -> AudioProcessor:
    """
    获取音频处理器单例
    
    Args:
        config: 配置对象（首次调用时需要）
        my_handle: 处理器对象（首次调用时需要）
    
    Returns:
        AudioProcessor实例
    """
    global _audio_processor_instance
    if _audio_processor_instance is None:
        if config is None:
            raise ValueError("首次调用需要提供config参数")
        _audio_processor_instance = AudioProcessor(config, my_handle)
    return _audio_processor_instance


def create_audio_processor(config: Config, my_handle: My_handle = None) -> AudioProcessor:
    """
    创建音频处理器实例
    
    Args:
        config: 配置对象
        my_handle: 处理器对象
        
    Returns:
        AudioProcessor实例
    """
    return AudioProcessor(config, my_handle)
