"use client";

import { useEffect, useRef, useState } from "react";

import { macroMonth, macroValue } from "@/lib/macro/format";

interface Point {
  month: string;
  value: string | null;
}

function tickUnit(span: number): number {
  const scale = 10 ** Math.floor(Math.log10(span / 4));
  return ([1, 2, 5, 10].find((candidate) => candidate * scale >= span / 4) ?? 10) * scale;
}

function monthIndex(month: string) {
  return Number(month.slice(0, 4)) * 12 + Number(month.slice(5, 7)) - 1;
}

export function MacroChart({ points, name, unit }: { points: Point[]; name: string; unit: string }) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const midpoint = useRef({ left: 52, width: 0 });
  const [active, setActive] = useState<number | null>(null);
  const selected = points[active ?? points.length - 1];

  useEffect(() => {
    const element = canvas.current;
    if (!element || points.length === 0) return;
    const context = element.getContext("2d");
    const values = points.filter(({ value }) => value !== null).map(({ value }) => Number(value));
    if (!context || values.length === 0) return;
    const draw = () => {
      const { width, height } = element.getBoundingClientRect();
      const dpr = window.devicePixelRatio || 1;
      element.width = Math.round(width * dpr);
      element.height = Math.round(height * dpr);
      context.scale(dpr, dpr);
      const colors = getComputedStyle(element);
      const left = 51;
      const right = width - 18;
      const top = 14;
      const bottom = height - 31;
      midpoint.current = { left, width: right - left };
      const first = monthIndex(points[0].month);
      const spanMonths = Math.max(1, monthIndex(points[points.length - 1].month) - first);
      const x = (month: string) => left + (monthIndex(month) - first) / spanMonths * (right - left);
      const smallest = Math.min(...values);
      const largest = Math.max(...values);
      const step = tickUnit(largest - smallest || Math.max(1, Math.abs(largest) * 0.1));
      const low = Math.floor(smallest / step) * step - (smallest === largest ? step : 0);
      const high = Math.ceil(largest / step) * step + (smallest === largest ? step : 0);
      const y = (value: number) => bottom - (value - low) / (high - low) * (bottom - top);
      context.font = "11px system-ui, sans-serif";
      context.textBaseline = "middle";
      context.textAlign = "right";
      context.fillStyle = colors.getPropertyValue("--text-muted");
      context.strokeStyle = colors.getPropertyValue("--border");
      context.lineWidth = 1;
      for (let tick = low; tick <= high + step / 10; tick += step) {
        const row = y(tick);
        context.beginPath();
        context.moveTo(left, row);
        context.lineTo(right, row);
        context.stroke();
        context.fillText(Number(tick.toFixed(2)).toLocaleString("en-US"), left - 7, row);
      }

      context.textAlign = "center";
      const labels = Math.min(points.length, width < 500 ? 3 : 6);
      for (let index = 0; index < labels; index += 1) {
        const position = Math.round((points.length - 1) * index / Math.max(1, labels - 1));
        const point = points[position];
        const label = macroMonth(point.month);
        const half = context.measureText(label).width / 2;
        context.fillText(label, Math.min(width - half, Math.max(half, x(point.month))), height - 12);
      }
      context.strokeStyle = colors.getPropertyValue("--accent");
      context.fillStyle = context.strokeStyle;
      context.lineWidth = 2;
      context.lineJoin = "round";
      context.beginPath();
      let prior: number | null = null;
      for (const point of points) {
        if (point.value === null) {
          prior = null;
          continue;
        }
        const month = monthIndex(point.month);
        const horizontal = x(point.month);
        const vertical = y(Number(point.value));
        if (prior === month - 1) context.lineTo(horizontal, vertical);
        else context.moveTo(horizontal, vertical);
        prior = month;
      }
      context.stroke();
      if (points.length <= 18) {
        for (const point of points) {
          if (point.value === null) continue;
          context.beginPath();
          context.arc(x(point.month), y(Number(point.value)), 2.5, 0, 2 * Math.PI);
          context.fill();
        }
      }
    };
    const resize = new ResizeObserver(draw);
    resize.observe(element);
    const theme = new MutationObserver(draw);
    theme.observe(document.documentElement, { attributeFilter: ["data-theme"] });
    draw();
    return () => {
      resize.disconnect();
      theme.disconnect();
    };
  }, [points]);

  return (
    <figure>
      <figcaption className="mb-1 flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 text-xs text-slate-400">
        <span>Current vintage · {unit}</span>
        {selected ? <span className="font-medium tabular-nums text-slate-300">{macroMonth(selected.month)} · {macroValue(selected.value, unit)}</span> : null}
      </figcaption>
      <canvas
        ref={canvas}
        aria-label={`${name} history chart. Monthly values are listed in the table below.`}
        role="img"
        className="block h-56 w-full sm:h-72"
        onPointerMove={(event) => {
          if (points.length < 2 || midpoint.current.width <= 0) return;
          const ratio = (event.clientX - event.currentTarget.getBoundingClientRect().left - midpoint.current.left) / midpoint.current.width;
          const target = monthIndex(points[0].month) + (monthIndex(points[points.length - 1].month) - monthIndex(points[0].month)) * ratio;
          let closest = 0;
          points.forEach((point, index) => {
            if (Math.abs(monthIndex(point.month) - target) < Math.abs(monthIndex(points[closest].month) - target)) closest = index;
          });
          setActive(closest);
        }}
        onPointerLeave={() => setActive(null)}
      />
    </figure>
  );
}
