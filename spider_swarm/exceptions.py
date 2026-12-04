
class TransformTypeError(TypeError):
    pass


class OutputError(Exception):
    pass

class SpiderTypeError(TypeError):
    pass

class ItemInitError(Exception):
    pass

class ItemAttributeError(Exception):
    pass

class DecodeError(Exception):
    pass

class MiddlewareInitError(Exception):
    pass

class InvalidOutput(Exception):
    pass

class PipelineInitError(Exception):
    pass

class RequestMethodError(Exception):
    pass

class IgnoreRequest(Exception):
    """请求被中间件主动忽略。msg 用于统计 ignore_reason，缺省为空字符串。"""

    def __init__(self, msg: str = ""):
        self.msg = msg
        super().__init__(msg)

class NotConfigured(Exception):
    pass

class ExtensionInitError(Exception):
    pass

class ReceiverTypeError(Exception):
    pass