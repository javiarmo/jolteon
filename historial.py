"""
Convierte historial.csv en historial.md, que GitHub renderiza como tabla.
Se ejecuta automáticamente después de cada reserva.
"""

import csv
import os
from collections import Counter

CSV = "historial.csv"
MD = "historial.md"

ICONOS = {
    "RESERVADA": "⛳",
    "PRUEBA": "🧪",
    "SIN_HUECO": "❌",
    "NO_ABRIO": "⏳",
    "DIA_INCORRECTO": "⚠️",
    "TIMEOUT": "🐌",
    "ERROR": "💥",
}


def main():
    if not os.path.exists(CSV):
        print("No hay historial todavía")
        return

    with open(CSV, encoding="utf-8") as f:
        filas = list(csv.DictReader(f))

    if not filas:
        print("Historial vacío")
        return

    total = len(filas)
    conseguidas = sum(1 for r in filas if r["resultado"] == "RESERVADA")
    reales = sum(1 for r in filas
                 if r["resultado"] in ("RESERVADA", "SIN_HUECO"))
    exito = f"{conseguidas}/{reales}" if reales else "—"

    # Latencia media: cuánto se tarda desde la apertura hasta el clic
    lat = [float(r["seg_tras_apertura"]) for r in filas
           if r.get("seg_tras_apertura")]
    lat_media = f"{sum(lat)/len(lat):.1f}s" if lat else "—"
    lat_peor = f"{max(lat):.1f}s" if lat else "—"

    # Vueltas de sondeo
    vueltas = [int(r["vueltas_sondeo"]) for r in filas
               if r.get("vueltas_sondeo")]
    v_media = f"{sum(vueltas)/len(vueltas):.1f}" if vueltas else "—"

    horas = Counter(r["hora_conseguida"] for r in filas
                    if r["hora_conseguida"])

    out = ["# Historial de reservas", ""]
    out += [
        "| Métrica | Valor |",
        "|---|---|",
        f"| Ejecuciones | {total} |",
        f"| Reservas conseguidas | {exito} |",
        f"| Segundos hasta el clic (media) | {lat_media} |",
        f"| Segundos hasta el clic (peor) | {lat_peor} |",
        f"| Vueltas de sondeo (media) | {v_media} |",
        "",
    ]

    if horas:
        out += ["**Horas conseguidas:** " +
                ", ".join(f"{h} ({n})" for h, n in horas.most_common()), ""]

    out += [
        "## Detalle",
        "",
        "| Ejecución | Resultado | Día reservado | Hora | Vueltas | Seg. | Notas |",
        "|---|---|---|---|---|---|---|",
    ]

    for r in reversed(filas):          # lo más reciente arriba
        icono = ICONOS.get(r["resultado"], "")
        out.append(
            f"| {r['inicio']} | {icono} {r['resultado']} | "
            f"{r['fecha_reservada'] or '—'} | {r['hora_conseguida'] or '—'} | "
            f"{r['vueltas_sondeo'] or '—'} | {r['seg_tras_apertura'] or '—'} | "
            f"{r['detalle'] or ''} |"
        )

    out += ["", "_Generado automáticamente. No editar a mano._"]

    with open(MD, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    print(f"historial.md generado con {total} ejecuciones")


if __name__ == "__main__":
    main()
