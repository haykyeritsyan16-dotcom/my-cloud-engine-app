"""One-time helper: turns the Maia-3 model into a small ONNX file that runs in a phone browser,
and writes a few reference answers so the phone code can be checked exactly.
Run:  maia-export     (needs:  python -m pip install onnx onnxruntime)"""
import json
import os
import sys

OUT = os.path.join(os.path.expanduser("~"), "maia_export")


def main():
    import torch
    from maia3 import uci as U
    os.makedirs(OUT, exist_ok=True)
    cfg = U.parse_args(["--temperature", "0", "--model", "maia3-5m", "--use-uci-history", "--elo", "2500", "--multipv", "5"])
    import torch.nn.functional as F

    def rms_norm(x, normalized_shape, weight=None, eps=None):
        # plain-math version of RMSNorm (the built-in one is not accepted by the ONNX exporter)
        e = 1.1920929e-07 if eps is None else eps
        y = x * torch.rsqrt(x.pow(2).mean(dim=-1, keepdim=True) + e)
        return y * weight if weight is not None else y
    F.rms_norm = rms_norm
    eng = U.Maia3UCIEngine(cfg)
    eng.ensure_model_loaded()
    model = eng.model.eval().to("cpu")

    class W(torch.nn.Module):
        def __init__(self, m):
            super().__init__()
            self.m = m

        def forward(self, tokens, self_elo, oppo_elo):
            return self.m(tokens, self_elo, oppo_elo)[0]

    eng.cmd_position("position startpos")
    tok = eng._tokens_from_history(eng.history).unsqueeze(0).float()
    se = torch.tensor([2500], dtype=torch.long)
    oe = torch.tensor([2500], dtype=torch.long)
    path = os.path.join(OUT, "maia3-5m.onnx")
    torch.onnx.export(W(model), (tok, se, oe), path, input_names=["tokens", "self_elo", "oppo_elo"],
                      output_names=["logits"], opset_version=17, dynamo=False)
    print("model written:", path, "%.1f MB" % (os.path.getsize(path) / 1e6))

    import numpy as np
    import onnxruntime as ort
    sess = ort.InferenceSession(path)
    ref = model(tok, se, oe)[0].detach().numpy()
    got = sess.run(None, {"tokens": tok.numpy(), "self_elo": se.numpy(), "oppo_elo": oe.numpy()})[0]
    print("max difference torch vs onnx:", float(np.abs(ref - got).max()))

    cases = [
        ("position startpos", 2500),
        ("position startpos moves e2e4", 2500),
        ("position startpos moves e2e4 c7c5 g1f3 d7d6 d2d4 c5d4 f3d4 g8f6 b1c3 a7a6", 2000),
        ("position startpos moves d2d4 g8f6 c2c4 e7e6 b1c3 f8b4 e2e3 e8g8 f1d3 d7d5 g1f3 c7c5 e1g1 b8c6", 2800),
        ("position fen r3k2r/pppq1ppp/2n1bn2/3pp3/3PP3/2N1BN2/PPPQ1PPP/R3K2R w KQkq - 0 1", 2300),
    ]
    golden = {"history": int(cfg.history), "include_time_info": bool(cfg.include_time_info), "cases": []}
    for pos, elo in cases:
        eng.self_elo = eng.oppo_elo = elo
        eng.cmd_position(pos)
        t = eng._tokens_from_history(eng.history).float()
        move, top = eng.score_moves()
        golden["cases"].append({
            "position": pos, "elo": elo, "tokens_shape": list(t.shape),
            "tokens_sum": float(t.sum()),
            "top": [{"uci": i["move"].uci(), "p": float(i["policy"])} for i in top],
        })
    gp = os.path.join(OUT, "golden.json")
    json.dump(golden, open(gp, "w"), indent=1)
    print("reference written:", gp)
    print("\nDone. Now send me the two files in the folder:", OUT)


if __name__ == "__main__":
    try:
        main()
    except ImportError as e:
        print("Missing:", e, "\nRun this first:  python -m pip install onnx onnxruntime")
        sys.exit(1)
