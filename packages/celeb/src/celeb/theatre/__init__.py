"""通用 Web 宿主。Auditorium 托管 Act，Theatre 提供运行管理和托盘。"""
from ..dialogue import Dialogue, Ear, Voice
from .auditorium import Act, Auditorium, sse_frame
from .theatre import Theatre

__all__ = ('Act', 'Auditorium', 'Theatre', 'Dialogue', 'Ear', 'Voice', 'sse_frame')
