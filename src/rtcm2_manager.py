# -*- coding: utf-8 -*-
"""
RTCM2解析管理器
"""

import threading
import time
from typing import Dict, Optional, Callable, Any
from .logger import log_debug, log_info, log_warning, log_error


class RTCM2ParserManager:
    """RTCM2解析管理器 - 兼容原parser_manager接口"""
    
    def __init__(self):
        self.parsers: Dict[str, Any] = {}  # RTCMParserThread实例
        self.web_parsers: Dict[str, Any] = {}  # Web解析线程实例（单独管理）
        self.str_parsers: Dict[str, Any] = {}  # STR修正线程实例（单独管理）
        self.current_web_mount: Optional[str] = None  # 当前活跃的Web解析挂载点
        self.lock = threading.RLock()
        log_info("RTCM2数据解析管理器初始化完成")

    def start_parser(self, mount_name: str, mode: str = "str_fix", duration: int = 30, 
                     push_callback: Optional[Callable[[Dict], None]] = None) -> bool:
        """启动解析器（兼容原接口）"""
        # 先停掉旧解析器，且不要在持锁状态下 join 线程：
        # stop() 需要等解析线程退出，持锁会连带堵住所有 get_result/stop_parser 调用。
        with self.lock:
            has_existing = mount_name in self.parsers
        if has_existing:
            self.stop_parser(mount_name)

        with self.lock:
            try:
                # 动态导入避免循环导入
                from .rtcm2 import start_str_fix_parser, start_web_parser
                
                if mode == "str_fix":
                    parser = start_str_fix_parser(mount_name, duration, push_callback)
                    # STR修正模式：添加到STR解析器字典
                    self.str_parsers[mount_name] = parser
                    log_info(f"启动RTCM解析对 [挂载点: {mount_name}进行STR修正, 时长: {duration}s]")
                else:  # realtime_web
                    parser = start_web_parser(mount_name, push_callback)
                    # Web解析模式：添加到Web解析器字典
                    self.web_parsers[mount_name] = parser
                    log_info(f"启动Web端[挂载点: {mount_name}RTCM数据解析]")
                
                # 保持原有兼容性
                self.parsers[mount_name] = parser
                log_info(f"已启动对[挂载点: {mount_name}, 模式: {mode}]的RTCM数据解析")
                return True
            except Exception as e:
                log_error(f"启动对[挂载点: {mount_name}]的RTCM数据解析失败: {str(e)}")
                return False

    def stop_parser(self, mount_name: str):
        """停止解析器（兼容原接口）

        只在锁内摘除引用，parser.stop() 放到锁外：stop 会 join 解析线程，
        持锁 join 会把 get_result / start_parser 等调用一起卡住。
        """
        with self.lock:
            parser = self.parsers.pop(mount_name, None)
            in_web = self.web_parsers.pop(mount_name, None) is not None
            in_str = self.str_parsers.pop(mount_name, None) is not None

        if parser is None:
            return

        try:
            parser.stop()
        except Exception as e:
            log_warning(f"停止解析器失败 [挂载点: {mount_name}]: {e}")

        if in_web:
            log_info(f"Web端对[挂载点: {mount_name}]RTCM数据解析已关闭")
        elif in_str:
            log_info(f"已关闭对[挂载点: {mount_name}]的STR修正解析")
        else:
            log_info(f"已关闭对[挂载点: {mount_name}]的RTCM数据解析")
             
    def get_result(self, mount_name: str) -> Optional[Dict]:
        """获取解析结果（兼容原接口）"""
        with self.lock:
            parser = self.parsers.get(mount_name)
            if parser:
                # 获取rtcm2.py的解析结果并转换为兼容格式
                result = parser.result.copy()
                
                # 转换为原接口期望的格式
                converted_result = self._convert_result_format(result)
                log_debug(f"获取解析结果 [挂载点: {mount_name}]: {converted_result is not None}")
                return converted_result
            
            log_debug(f"未找到解析器 [挂载点: {mount_name}]")
            return None

    def _convert_result_format(self, result: Dict) -> Dict:
        """将rtcm2.py的结果格式转换为原接口期望的格式"""
        converted = {
            "mount": result.get("mount"),
            "bitrate": result.get("bitrate", 0),
            "total_messages": sum(result.get("message_stats", {}).get("types", {}).values()),
            "last_update": time.time()
        }
        
        # 位置信息转换
        location = result.get("location")
        if location:
            converted.update({
                "station_id": location.get("station_id"),
                "lat": location.get("lat"),
                "lon": location.get("lon"),
                "country": location.get("country"),
                "city": location.get("city")
            })
        
        # 设备信息转换
        device = result.get("device")
        if device:
            converted.update({
                "receiver": device.get("receiver"),
                "antenna": device.get("antenna"),
                "firmware": device.get("firmware")
            })
        
        # 消息统计转换
        msg_stats = result.get("message_stats", {})
        if msg_stats:
            # GNSS系统组合
            gnss_set = msg_stats.get("gnss", set())
            converted["gnss_combined"] = "+".join(sorted(gnss_set)) if gnss_set else "N/A"
            
            # 载波组合
            carriers_set = msg_stats.get("carriers", set())
            converted["carrier_combined"] = "+".join(sorted(carriers_set)) if carriers_set else "N/A"
            
            # 消息类型字符串
            frequency = msg_stats.get("frequency", {})
            if frequency:
                msg_types_list = [f"{msg_id}({freq})" for msg_id, freq in frequency.items()]
                converted["message_types_str"] = ",".join(msg_types_list)
            else:
                converted["message_types_str"] = "N/A"
        
        return converted

    def stop_all(self):
        """停止所有解析器（兼容原接口）"""
        with self.lock:
            for mount_name in list(self.parsers.keys()):
                self.stop_parser(mount_name)
            log_info("所有解析器已停止")

    def get_parsed_mount_data(self, mount_name: str, limit: int = None) -> Optional[Dict]:
        """获取挂载点解析数据（兼容原接口）"""
        return self.get_result(mount_name)

    def get_mount_statistics(self, mount_name: str) -> Optional[Dict]:
        """获取挂载点统计信息（兼容原接口）"""
        result = self.get_result(mount_name)
        if result:
            return {
                "bitrate": result.get("bitrate", 0),
                "total_messages": result.get("total_messages", 0),
                "last_update": result.get("last_update")
            }
        return None

    def get_parser_status(self) -> Dict:
        """获取解析器状态信息"""
        with self.lock:
            return {
                "total_parsers": len(self.parsers),
                "web_parsers": len(self.web_parsers),
                "str_parsers": len(self.str_parsers),
                "current_web_mount": self.current_web_mount,
                "web_mounts": list(self.web_parsers.keys()),
                "str_mounts": list(self.str_parsers.keys())
            }

# 全局单例管理器
parser_manager = RTCM2ParserManager()
