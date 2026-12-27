"""Local TRELLIS.2 sparse attention compatibility via PyTorch SDPA."""
import torch
from torch.nn.functional import scaled_dot_product_attention

def flash_attn_varlen_func(q, k, v, cu_seqlens_q, cu_seqlens_k, max_seqlen_q, max_seqlen_k):
    def heads(x):
        return x.transpose(0, 1).unsqueeze(0)
    qs, ks = cu_seqlens_q.tolist(), cu_seqlens_k.tolist()
    assert len(qs) == len(ks)
    result = []
    for a,b,c,d in zip(qs, qs[1:], ks, ks[1:]):
        output = scaled_dot_product_attention(heads(q[a:b]), heads(k[c:d]), heads(v[c:d]))
        result.append(output.squeeze(0).transpose(0, 1))
    return torch.cat(result)

def flash_attn_varlen_qkvpacked_func(qkv, cu_seqlens, max_seqlen):
    return flash_attn_varlen_func(*qkv.unbind(1), cu_seqlens, cu_seqlens, max_seqlen, max_seqlen)

def flash_attn_varlen_kvpacked_func(q, kv, *args, **kwargs):
    return flash_attn_varlen_func(q, *kv.unbind(1), *args, **kwargs)
