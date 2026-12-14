"""Função de intensidade de chegada de sessões (NHPP) — vira a curva do executor ramping-arrival-rate do k6.

taxa(t) = base * fator_dia(d) * perfil_horário(h)/média(perfil) * Π multiplicadores_de_pico(t)
`base` é calibrada para que um dia útil sem picos gere, em média, users * sessions_per_user_per_day sessões.
"""

from __future__ import annotations

from ragsim.config import TrafficCfg

DAY_S = 86_400.0


class RateFunction:
    def __init__(self, cfg: TrafficCfg, users: int) -> None:
        self.cfg = cfg
        prof = cfg.hourly_profile
        self._mean = sum(prof) / len(prof)
        self.base = users * cfg.sessions_per_user_per_day / DAY_S

    def day_factor(self, day: int) -> float:
        weekday = (self.cfg.start_weekday + day) % 7
        return self.cfg.weekend_factor if weekday >= 5 else 1.0

    def hourly(self, t_in_day: float) -> float:
        # Interpolação linear entre as horas (cíclica) — evita degraus artificiais.
        h = t_in_day / 3600.0
        i0 = int(h) % 24
        i1 = (i0 + 1) % 24
        frac = h - int(h)
        prof = self.cfg.hourly_profile
        return (prof[i0] * (1 - frac) + prof[i1] * frac) / self._mean

    def spike(self, t: float) -> float:
        day, tin = divmod(t, DAY_S)
        mult = 1.0
        for s in self.cfg.spikes:
            if s.day is not None and s.day != int(day):
                continue
            start = s.at_hour * 3600.0
            if start <= tin < start + s.duration_min * 60.0:
                mult *= s.multiplier
        return mult

    def __call__(self, t: float) -> float:
        day, tin = divmod(t, DAY_S)
        return self.base * self.day_factor(int(day)) * self.hourly(tin) * self.spike(t)

    def expected_count(self, t0: float, t1: float, step: float = 30.0) -> float:
        n = max(1, int((t1 - t0) / step))
        h = (t1 - t0) / n
        return sum(self(t0 + (k + 0.5) * h) for k in range(n)) * h
