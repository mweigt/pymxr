# pymxr

A Python driver for the **MXR Microbox** integrated X-ray source (PS593), controlled over RS-232.

!!! danger "Ionising radiation"
    This software switches on an X-ray source. It does not replace shielding, interlocks,
    dosimetry, or the radiation-protection rules for your installation.
    Read [Safety](safety.md) first.

```bash
pip install git+https://github.com/mweigt/pymxr
```

```python
from pymxr import Microbox

with Microbox("COM3") as mb:
    mb.xray_on(kv=40, watts=5)
    print(mb.status())
```

- [Usage](usage.md): connecting, setpoints, monitoring, conditioning, errors.
- [Simulator](simulator.md): working without hardware.
- [API reference](api.md)
- [Firmware findings](probe-findings.md): how the real firmware differs from the manual.
