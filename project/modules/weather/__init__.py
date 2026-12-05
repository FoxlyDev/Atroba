"""Native Windows Weather engine embedded into Control Center.

The visual effects run in a native worker thread hosted by the Control Center
process. There is no standalone Weather executable.
"""
from .bridge import WeatherNativeEngine, WeatherEngineError

__all__ = ["WeatherNativeEngine", "WeatherEngineError"]
