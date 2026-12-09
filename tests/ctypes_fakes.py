"""支持 ctypes 函数签名赋值的 DLL 测试替身。"""


class _Func:
    """像 ctypes 的函数对象：调用方可以往上设 restype / argtypes。"""

    def __init__(self, func):
        self._func = func
        self.restype = None
        self.argtypes = None

    def __call__(self, *args):
        return self._func(*args)


class FakeDll:
    """把有状态的对象包成「像 ctypes 的 DLL」，供被测代码设函数签名。"""

    def __init__(self, target):
        object.__setattr__(self, "_target", target)
        object.__setattr__(self, "_funcs", {})

    def __getattr__(self, name):
        funcs = object.__getattribute__(self, "_funcs")
        if name not in funcs:
            attr = getattr(object.__getattribute__(self, "_target"), name)
            if not callable(attr):
                return attr
            funcs[name] = _Func(attr)
        return funcs[name]
