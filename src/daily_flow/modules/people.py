"""把画面里的人一个个框出来。只管哪里有人，是不是伪装者看游戏自己给的线索。

用旷视的 YOLOX-Nano（Apache 2.0，见 THIRD_PARTY.md），由认字也在用的 OpenVINO 在处理器上跑，不联网，一次约 .03 秒。
偶尔把邮筒、雕像当成人，走廊深处的人会漏；准星对上去没有反应就换下一个。"""
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

MODEL = Path(__file__).resolve().parents[3]/'assets/models/yolox_nano.onnx'
SIDE = 416              # 模型看的画面边长
SCORE = .3              # 12-25 街上 460 张：站着、走着的人多在 .5 以上
OVERLAP = .5            # 两个框重叠这么多就是同一个人
THREADS = 4             # 占满处理器会拖慢游戏


@dataclass(frozen=True)
class Person:
    left: float
    top: float
    right: float
    bottom: float
    score: float

    @property
    def tall(self):
        return self.bottom-self.top


@lru_cache(maxsize=1)
def _model():
    import openvino
    net = openvino.Core().compile_model(str(MODEL), 'CPU', {'INFERENCE_NUM_THREADS': THREADS, 'PERFORMANCE_HINT': 'LATENCY'})
    cells = []
    for stride in (8, 16, 32):
        count = SIDE//stride
        y, x = np.mgrid[:count, :count]
        cells.append(np.stack((x, y, np.full_like(x, stride)), 2).reshape(-1, 3))
    return net.create_infer_request(), np.concatenate(cells).astype(np.float32)


def load():
    """先把模型读进来，头一次要约一秒。"""
    _model()


def find(frame):
    """画面里的人，得分高的在前，坐标和 frame 一样。"""
    height, width = frame.shape[:2]
    scale = SIDE/max(height, width)
    small = cv2.resize(frame[..., :3], (round(width*scale), round(height*scale)), interpolation=cv2.INTER_AREA)
    canvas = np.full((SIDE, SIDE, 3), 114, np.uint8)
    canvas[:small.shape[0], :small.shape[1]] = small
    request, cells = _model()
    request.infer([canvas.astype(np.float32).transpose(2, 0, 1)[None]])
    out = request.get_output_tensor(0).data[0]
    score = out[:, 4]*out[:, 5]                         # 第 0 类是人
    keep = score > SCORE
    out, cell, score = out[keep], cells[keep], score[keep]
    centre, half = (out[:, :2]+cell[:, :2])*cell[:, 2:], np.exp(out[:, 2:4])*cell[:, 2:]/2
    boxes, order, found = np.concatenate((centre-half, centre+half), 1)/scale, score.argsort()[::-1], []
    while len(order):
        best, order = order[0], order[1:]
        box = boxes[best]
        found.append(Person(*box.round(1).tolist(), round(float(score[best]), 2)))
        near, far = np.maximum(box[:2], boxes[order, :2]), np.minimum(box[2:], boxes[order, 2:])
        both = np.prod(np.clip(far-near, 0, None), axis=1)
        order = order[both/(np.prod(box[2:]-box[:2])+np.prod(boxes[order, 2:]-boxes[order, :2], axis=1)-both) < OVERLAP]
    return found
