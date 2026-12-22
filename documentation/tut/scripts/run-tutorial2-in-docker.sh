#!/bin/bash

set -euo pipefail

# Determine container name: use $1 if provided, otherwise construct from current folder name
CONTAINER_NAME="${1:-$(basename $(pwd))-server-1}"

echo "[TUTORIAL-RUNNER] RUNNING TUTORIAL 2 (ADDING SOLAR FORECAST) ..."
echo "------------------------------------------------------------"

TOY_VARS=$(docker exec -i "$CONTAINER_NAME" flexmeasures add toy-account --kind battery --shell-vars | grep '^FM_TOY_')
eval "$TOY_VARS"

echo "[TUTORIAL-RUNNER] loading solar production data..."

# Tomorrow in Amsterdam, as in the +01:00 offsets below and in tutorials 4 and 5, so all tutorials agree on the date, whatever the timezone of the machine running them.
TOMORROW=$(TZ=Europe/Amsterdam date --date="next day" '+%Y-%m-%d')

echo "Hour,Production
${TOMORROW}T00:00:00,0
${TOMORROW}T01:00:00,0
${TOMORROW}T02:00:00,0
${TOMORROW}T03:00:00,0
${TOMORROW}T04:00:00,10
${TOMORROW}T05:00:00,30
${TOMORROW}T06:00:00,60
${TOMORROW}T07:00:00,100
${TOMORROW}T08:00:00,140
${TOMORROW}T09:00:00,170
${TOMORROW}T10:00:00,190
${TOMORROW}T11:00:00,210
${TOMORROW}T12:00:00,220
${TOMORROW}T13:00:00,210
${TOMORROW}T14:00:00,190
${TOMORROW}T15:00:00,170
${TOMORROW}T16:00:00,140
${TOMORROW}T17:00:00,100
${TOMORROW}T18:00:00,60
${TOMORROW}T19:00:00,30
${TOMORROW}T20:00:00,10
${TOMORROW}T21:00:00,0
${TOMORROW}T22:00:00,0
${TOMORROW}T23:00:00,0" > solar-tomorrow.csv

docker cp solar-tomorrow.csv $CONTAINER_NAME:/app/

echo "[TUTORIAL-RUNNER] adding source ..."
docker exec -it "$CONTAINER_NAME" flexmeasures add source --name "toy-forecaster" --type forecaster
DATA_SOURCES=$(docker exec -i "$CONTAINER_NAME" flexmeasures show data-sources)
SOURCE_IDS=$(awk '/^type: / {forecaster = ($0 == "type: forecaster")} forecaster && $1 ~ /^[0-9]+$/ && $2 == "toy-forecaster" {print $1}' <<< "$DATA_SOURCES")
if [[ $(wc -w <<< "$SOURCE_IDS") -ne 1 ]]; then
  echo "[TUTORIAL-RUNNER] Expected exactly one toy-forecaster data source, found: ${SOURCE_IDS:-none}" >&2
  exit 1
fi

echo "[TUTORIAL-RUNNER] adding beliefs ..."
docker exec -it $CONTAINER_NAME flexmeasures add beliefs --sensor ${FM_TOY_SOLAR_SENSOR_ID} --source "$SOURCE_IDS" /app/solar-tomorrow.csv --timezone Europe/Amsterdam
echo "[TUTORIAL-RUNNER] showing beliefs ..."
docker exec -it $CONTAINER_NAME flexmeasures show beliefs --sensor ${FM_TOY_SOLAR_SENSOR_ID} --start ${TOMORROW}T07:00:00+01:00 --duration PT12H

echo "[TUTORIAL-RUNNER] update schedule taking solar into account ..."
docker exec -it $CONTAINER_NAME flexmeasures add schedule --sensor ${FM_TOY_BATTERY_SENSOR_ID} \
  --start ${TOMORROW}T07:00+01:00 --duration PT12H --soc-at-start 50% \
  --flex-context '{"inflexible-production": [{"sensor": '"${FM_TOY_SOLAR_SENSOR_ID}"'}]}' \
  --flex-model '{"soc-min": "50 kWh"}'

echo "[TUTORIAL-RUNNER] showing schedule ..."
docker exec -it $CONTAINER_NAME flexmeasures show beliefs --sensor ${FM_TOY_BATTERY_SENSOR_ID} --start ${TOMORROW}T07:00:00+01:00 --duration PT12H

#echo ""
#echo "[TUTORIAL-RUNNER] DEMONSTRATING CUSTOM SCHEDULING RESOLUTION ..."
#echo "[TUTORIAL-RUNNER] The previous schedule used the sensor's native 15-minute resolution (PT15M)."
#echo "[TUTORIAL-RUNNER] Now we'll create a schedule with hourly resolution (PT1H) for faster computation."
#echo "[TUTORIAL-RUNNER] This is useful when exact timing is less critical or for long planning horizons."
#echo ""
#
#echo "[TUTORIAL-RUNNER] creating hourly-resolution schedule ..."
#docker exec -it $CONTAINER_NAME flexmeasures add schedule --sensor ${FM_TOY_BATTERY_SENSOR_ID} \
#  --start ${TOMORROW}T07:00+01:00 --duration PT12H --soc-at-start 50% \
#  --resolution PT1H \
#  --flex-context '{"inflexible-production": [{"sensor": '"${FM_TOY_SOLAR_SENSOR_ID}"'}]}' \
#  --flex-model '{"soc-min": "50 kWh"}'
#
#echo "[TUTORIAL-RUNNER] showing hourly-resolution schedule ..."
#echo "[TUTORIAL-RUNNER] Notice the schedule still has 15-minute data points, but values only change each hour."
#docker exec -it $CONTAINER_NAME flexmeasures show beliefs --sensor ${FM_TOY_BATTERY_SENSOR_ID} --start ${TOMORROW}T07:00:00+01:00 --duration PT12H
