"""Quartz event descriptions without loading or calling the real OS API."""
from types import SimpleNamespace
import unittest
import sys
from src.macos_backend import MacOSInputBackend


class QuartzDouble:
    kCGEventMouseSubtypeTabletPoint=1
    def __init__(self):
        self.posted=[]
    def __getattr__(self,name):
        if name.startswith("kCG"):
            return name
        raise AttributeError(name)
    def CGMainDisplayID(self):
        return 1
    def CGDisplayBounds(self,_):
        return SimpleNamespace(origin=SimpleNamespace(x=0,y=0),
                               size=SimpleNamespace(width=1920,height=1080))
    def CGEventSourceCreate(self,_):
        return object()
    def CGEventCreate(self,_):
        return {}
    def CGEventSetType(self,e,t):
        e["type"]=t
    def CGEventSetLocation(self,e,p):
        e["position"]=p
    def CGEventCreateMouseEvent(self,source,t,p,b):
        return {"type":t,"position":p,"button":b}
    def CGEventSetIntegerValueField(self,e,k,v):
        e[k]=v
    def CGEventSetDoubleValueField(self,e,k,v):
        e[k]=v
    def CGEventPost(self,tap,e):
        self.posted.append(dict(e))


class MacBackendTests(unittest.TestCase):
    def test_hover_stroke_pressure_tilt_and_proximity(self):
        q=QuartzDouble()
        b=MacOSInputBackend(q)
        b.move(100,200,0,.1,-.2,False)
        b.pen_down(100,200,.7,.1,-.2,False)
        b.move(101,202,.8,.2,-.3,False)
        b.pen_up(101,202)
        b.pen_leave(101,202)
        b.pen_leave(101,202)
        self.assertEqual([e["type"] for e in q.posted], [
            "kCGEventTabletProximity","kCGEventMouseMoved","kCGEventLeftMouseDown",
            "kCGEventLeftMouseDragged","kCGEventLeftMouseUp","kCGEventTabletProximity"])
        drag=q.posted[3]
        self.assertEqual(drag["kCGTabletEventPointPressure"],.8)
        self.assertEqual(drag["kCGTabletEventTiltX"],.2)
        self.assertEqual(drag["kCGTabletEventTiltY"],-.3)
        self.assertEqual(drag["kCGMouseEventSubtype"],1)
        self.assertEqual(q.posted[-1]["kCGTabletProximityEventEnterProximity"],0)

    def test_eraser_and_auxiliary_button_independent_of_tip(self):
        q=QuartzDouble()
        b=MacOSInputBackend(q)
        b.move(12,34,0,0,0,True)
        b.button_down(12,34)
        b.pen_down(13,35,.5,0,0,True)
        b.pen_leave(13,35)
        self.assertEqual(q.posted[0]["kCGTabletProximityEventPointerType"],b.ERASER)
        self.assertEqual([e["type"] for e in q.posted[-3:]], [
            "kCGEventRightMouseUp","kCGEventLeftMouseUp","kCGEventTabletProximity"])


if sys.platform == "darwin":
    class QuartzAvailabilityTests(unittest.TestCase):
        def test_real_quartz_exports_adapter_symbols_without_injecting(self):
            # A Mac-only import contract; no permission prompts or event posting.
            import Quartz as q
            for name in (
                "CGEventCreate", "CGEventSetType", "CGEventSetLocation", "CGEventPost",
                "CGEventCreateMouseEvent", "CGEventSourceCreate", "CGDisplayBounds",
                "CGMainDisplayID", "CGEventSetIntegerValueField", "CGEventSetDoubleValueField",
                "kCGEventSourceStatePrivate", "kCGHIDEventTap", "kCGEventTabletProximity",
                "kCGEventMouseSubtypeTabletPoint", "kCGMouseEventSubtype",
                "kCGTabletProximityEventDeviceID", "kCGTabletProximityEventSystemTabletID",
                "kCGTabletProximityEventPointerID", "kCGTabletProximityEventPointerType",
                "kCGTabletProximityEventEnterProximity", "kCGTabletEventDeviceID",
                "kCGTabletEventPointX", "kCGTabletEventPointY", "kCGTabletEventPointButtons",
                "kCGMouseEventPressure", "kCGTabletEventPointPressure", "kCGTabletEventTiltX",
                "kCGTabletEventTiltY", "kCGMouseEventClickState", "kCGEventMouseMoved",
                "kCGEventLeftMouseDown", "kCGEventLeftMouseUp", "kCGEventLeftMouseDragged",
                "kCGEventRightMouseDown", "kCGEventRightMouseUp", "kCGEventRightMouseDragged",
                "kCGMouseButtonLeft", "kCGMouseButtonRight",
            ):
                with self.subTest(symbol=name):
                    self.assertTrue(hasattr(q, name), name)
