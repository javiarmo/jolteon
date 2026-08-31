name: Reserva golf Pineda

on:
  schedule:
    # GitHub trabaja en UTC. Dos disparos por dia para cubrir el cambio de
    # hora del 25 de octubre:
    #   19:30 UTC = 21:30 Madrid en horario de verano
    #   20:30 UTC = 21:30 Madrid en horario de invierno
    # El script mira la hora real de Madrid: el que no toca se cierra solo.
    # Dias 6 y 0 = sabado y domingo.
    - cron: '30 19 * * 6,0'
    - cron: '30 20 * * 6,0'
  workflow_dispatch:

jobs:
  reservar:
    runs-on: ubuntu-latest
    timeout-minutes: 150

    steps:
      - name: Descargar el codigo
        uses: actions/checkout@v4

      - name: Preparar Python
        uses: actions/setup-python@v5
        with:
          python-version: '3.12'

      - name: Instalar dependencias
        run: |
          pip install playwright python-dotenv
          playwright install --with-deps chromium

      - name: Ejecutar la reserva
        env:
          RCP_USER: ${{ secrets.RCP_USER }}
          RCP_PASS: ${{ secrets.RCP_PASS }}
          WA_PHONE: ${{ secrets.WA_PHONE }}
          WA_APIKEY: ${{ secrets.WA_APIKEY }}
          # HORA_OBJETIVO: '22:30:30'
          HORAS: '09:40,09:20,09:00,10:00'
          TEES: 'Tee 01 (Jugador 1)'
          MAX_INTENTOS: '3'
          MODO_PRUEBA: 'true'
          VERIFICAR_DIA: 'false'
          VER_NAVEGADOR: 'false'
        run: python reserva.py

      - name: Guardar la captura
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: captura
          path: '*.png'
          if-no-files-found: ignore
