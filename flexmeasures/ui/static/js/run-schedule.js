/** A deliberately small, on-demand wizard for a single device. */
export function initializeRunSchedule(root, config) {
    const el = name => root.querySelector(`[data-role="${name}"]`);
    let options = null;
    let checkedPeriod = null;
    let loading = false;
    let running = false;
    let generation = 0;
    let controller;
    let savedChoices = null;
    let demoChosen = false;
    const show = (name, visible) => el(name).classList.toggle('d-none', !visible);
    const notify = (message, type = 'info') => {
        el('status').textContent = message;
        el('status').classList.remove('d-none', 'alert-info', 'alert-success', 'alert-danger');
        el('status').classList.add(type === 'error' ? 'alert-danger' : `alert-${type}`);
        window.showToast(message, type);
    };
    const missing = value => value === null || value === undefined;
    const errorMessage = data => {
        const message = data.message || data.error || data;
        return typeof message === 'string' ? message : JSON.stringify(message);
    };
    const demoDayPrices = [90, 80, 75, 70, 65, 70, 90, 120, 150, 135, 110, 90,
        65, 45, 30, 50, 100, 160, 190, 180, 140, 115, 100, 90];
    const apiJsonHeaders = {'Content-Type': 'application/json'};
    const parseConfig = value => typeof value === 'string' ? JSON.parse(value) : (value || {});
    const normalizeOptions = value => Array.isArray(value)
        ? value.map(normalizeOptions)
        : value && typeof value === 'object'
            ? Object.fromEntries(Object.entries(value).map(([key, item]) => [key.replaceAll('-', '_'), normalizeOptions(item)]))
            : value;
    async function jsonResponse(response) {
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(errorMessage(data) || response.statusText);
        return data;
    }
    function period() {
        const start = new Date(el('start').value);
        const hours = Number(el('duration').value);
        if (!el('start').value || !Number.isFinite(start.getTime()) || !Number.isFinite(hours) || hours <= 0) {
            throw new Error('Choose a valid start time and a positive duration.');
        }
        const seconds = Math.round(hours * 3600);
        const end = new Date(start.getTime() + seconds * 1000);
        return {start: start.toISOString(), end: end.toISOString(), duration: `PT${seconds}S`};
    }
    function hasStartingSoc() {
        return Boolean(el('soc-source').value) ||
            (el('soc').value !== '' && el('soc').checkValidity());
    }
    function hasPowerCapacity() {
        return el('capacity').value !== '' && Number(el('capacity').value) > 0 && el('capacity').checkValidity();
    }
    function hasSocMin() {
        return el('soc-min').value !== '' && Number(el('soc-min').value) >= 0 && el('soc-min').checkValidity();
    }
    // One sentence for a single choice; otherwise a question and one line per destination (no bullets).
    function saveSummaryLines(choices) {
        const destinations = [
            ['flex-model', [
                choices.power_capacity && `power capacity ${choices.power_capacity}`,
                choices.state_of_charge_sensor && `state-of-charge sensor #${choices.state_of_charge_sensor}`,
                choices.soc_min && `minimum state of charge ${choices.soc_min}`,
            ].filter(Boolean)],
            ['flex-context', [
                choices.consumption_price_sensor && `consumption price sensor #${choices.consumption_price_sensor}`,
            ].filter(Boolean)],
        ].filter(([, items]) => items.length);
        const line = (text, className) => {
            const element = document.createElement('div');
            if (className) element.className = className;
            element.textContent = text;
            return element;
        };
        const [[firstDestination, firstItems]] = destinations;
        if (destinations.length === 1 && firstItems.length === 1) {
            return [line(`Save ${firstItems[0]} to this asset’s ${firstDestination}?`, 'mb-2')];
        }
        return [
            line('Save these choices as defaults for this asset?', 'mb-1'),
            ...destinations.map(([destination, items], index) => line(
                `${destination[0].toUpperCase()}${destination.slice(1)}: ${items.join(', ')}`,
                index === destinations.length - 1 ? 'mb-2' : ''
            )),
        ];
    }
    function selectedPrice() {
        return options?.price_sensors.find(sensor => String(sensor.id) === el('price').value);
    }
    function selectedSoc() {
        return options?.soc_sensors.find(sensor => String(sensor.id) === el('soc-source').value);
    }
    function priceEndsAt() {
        const selected = selectedPrice();
        return selected ? selected.price_ends_at : options?.price_ends_at;
    }
    function hoursWithKnownPrices() {
        return (Date.parse(priceEndsAt()) - Date.parse(el('start').value)) / 3600000;
    }
    function updateWarnings() {
        const socWarning = el('soc-warning');
        if (socWarning) socWarning.classList.toggle('d-none', hasStartingSoc());
        const socAgeWarning = el('soc-age-warning');
        if (socAgeWarning) {
            const selected = selectedSoc();
            const historical = selected && !selected.sensor_usable;
            socAgeWarning.classList.toggle('d-none', !historical);
            if (historical) socAgeWarning.textContent =
                `The reading from ${selected.event_start} (${selected.timezone}) is outside the scheduler’s state-of-charge lookup window. This run uses its value as the starting state of charge.`;
        }
        const capacityWarning = el('capacity-warning');
        if (capacityWarning) capacityWarning.classList.toggle('d-none', hasPowerCapacity());
        const socMinWarning = el('soc-min-warning');
        if (socMinWarning) socMinWarning.classList.toggle('d-none', hasSocMin());
        const priceWarning = el('price-warning');
        if (priceWarning) priceWarning.classList.toggle('d-none', Boolean(selectedPrice()));
        const configuredPriceWarning = el('configured-price-warning');
        const lastPriceEnd = priceEndsAt();
        if (configuredPriceWarning) {
            configuredPriceWarning.classList.toggle('d-none', !lastPriceEnd);
            if (lastPriceEnd) configuredPriceWarning.textContent =
                `Known consumption prices end at ${lastPriceEnd}. The scheduler uses the last known price through the end of the schedule.`;
        }
        const shorterHours = hoursWithKnownPrices();
        show('shorten-to-prices', shorterHours >= Number(el('duration').min) && shorterHours < Number(el('duration').value));
        const hasWarnings = [...el('warnings').children].some(note => !note.classList.contains('d-none'));
        show('warnings', hasWarnings);
        if (el('status').textContent.startsWith('Prerequisites checked.')) {
            el('status').textContent = hasWarnings ? 'Prerequisites checked. Review the notes before running.' : 'Prerequisites checked.';
        }
        return hasWarnings;
    }
    function updateReady() {
        let validPeriod = true;
        try {
            const range = period();
            validPeriod = checkedPeriod && range.start === checkedPeriod.start && range.duration === checkedPeriod.duration;
        } catch { validPeriod = false; }
        const hasSoc = hasStartingSoc();
        const hasPrice = Boolean(selectedPrice()) ||
            (options && !missing(options.consumption_price) && options.price_available !== false);
        const ready = options && options.power_sensors.length === 1 && validPeriod && hasPrice &&
            hasPowerCapacity() &&
            (!options.is_storage || !missing(options.soc_min) || hasSocMin()) &&
            (!options.requires_soc || hasSoc);
        el('run').disabled = loading || running || !ready;
        el('run-tooltip').title = el('run').disabled ? 'Disabled; check prerequisite warnings.' : '';
        el('run-tooltip').tabIndex = el('run').disabled ? 0 : -1;
        el('price').disabled = loading || running;
        el('shorten-to-prices').disabled = loading || running || !validPeriod;
        el('demo-price').disabled = loading || running;
        el('demo-profile').disabled = loading || running;
        el('capacity').disabled = loading || running;
        el('soc-min').disabled = loading || running;
        el('soc-source').disabled = loading || running;
        el('soc').disabled = running || Boolean(el('soc-source').value);
        el('soc-unit').disabled = el('soc').disabled;
        show('spinner', loading || running);
        updateWarnings();
    }
    function addOption(select, value, text) {
        const option = document.createElement('option');
        option.value = value;
        option.textContent = text;
        select.append(option);
    }
    function showSensorLink(output, sensor) {
        const link = document.createElement('a');
        link.href = sensor.url;
        link.textContent = sensor.name;
        output.replaceChildren(link, ` (${sensor.unit}, ID: ${sensor.id})`);
    }
    function updateSelectedPrice() {
        const sensor = selectedPrice();
        if (sensor) showSensorLink(el('selected-price'), sensor);
        else el('selected-price').replaceChildren();
        show('demo-price-group', Boolean(options && el('price').value === '__create_demo__'));
    }
    async function lookup() {
        if (running) return;
        const currentGeneration = ++generation;
        if (controller) controller.abort();
        controller = new AbortController();
        options = null;
        loading = true;
        show('retry', false);
        updateReady();
        try {
            const range = period();
            notify('Checking prerequisites and looking for price and state-of-charge data…');
            const url = new URL(config.optionsUrl, window.location.origin);
            url.searchParams.set('start-time', range.start);
            url.searchParams.set('end-time', range.end);
            if (/^\d+$/.test(el('price').value)) url.searchParams.set('price-sensor', el('price').value);
            const data = normalizeOptions(await jsonResponse(await fetch(url, {signal: controller.signal})));
            if (currentGeneration !== generation) return;
            options = data;
            checkedPeriod = range;
            const warnings = [...(data.warnings || [])];
            const powers = data.power_sensors;
            el('power').replaceChildren();
            if (powers.length === 1) showSensorLink(el('power'), powers[0]);
            if (!powers.length) {
                el('power').textContent = 'None; see info below.';
            } else if (powers.length > 1) {
                el('power').append('More than one (IDs: ');
                for (const [index, sensor] of powers.entries()) {
                    if (index) el('power').append(', ');
                    const link = document.createElement('a');
                    link.href = sensor.url;
                    link.textContent = String(sensor.id);
                    el('power').append(link);
                }
                el('power').append('); see info below.');
                warnings.push('This asset has multiple power sensors, so it is not supported by this Run schedule dialogue yet. Support for scheduling multiple power sensors here is coming soon. For now, configure multi-device scheduling in the flex-model and flex-context and use the scheduling API.');
            }
            const previousPrice = el('price').value;
            const hasConfiguredPrice = !missing(data.consumption_price);
            const canUseConfiguredPrice = hasConfiguredPrice && data.price_available !== false;
            const showPriceChoice = !canUseConfiguredPrice || Boolean(data.price_ends_at) ||
                data.price_sensors.some(sensor => String(sensor.id) === previousPrice);
            el('price').replaceChildren();
            el('price-label').textContent = canUseConfiguredPrice
                ? 'Use another price sensor for this run (optional)' : 'Consumption price sensor';
            addOption(el('price'), '', canUseConfiguredPrice ? 'Use the configured price' : 'Choose a price sensor');
            for (const sensor of data.price_sensors) addOption(el('price'), sensor.id, `${sensor.name} (${sensor.unit}, ID: ${sensor.id})`);
            if (data.can_create_demo_prices) addOption(el('price'), '__create_demo__', 'Create a demo price sensor…');
            const canKeepPrevious = Boolean(previousPrice) && showPriceChoice &&
                [...el('price').options].some(item => item.value === previousPrice) &&
                (previousPrice !== '__create_demo__' || demoChosen || !canUseConfiguredPrice);
            const defaultPrice = !canUseConfiguredPrice && !data.price_sensors.length && data.can_create_demo_prices
                ? '__create_demo__' : '';
            el('price').value = canKeepPrevious ? previousPrice : defaultPrice;
            if (el('price').value !== '__create_demo__') demoChosen = false;
            show('price-group', showPriceChoice);
            show('configured-price-group', hasConfiguredPrice);
            el('configured-price').replaceChildren();
            if (data.consumption_price_sensor) showSensorLink(el('configured-price'), data.consumption_price_sensor);
            else if (!missing(data.consumption_price)) el('configured-price').textContent =
                typeof data.consumption_price === 'string' || typeof data.consumption_price === 'number'
                    ? String(data.consumption_price) : 'Configured price sensor unavailable';
            updateSelectedPrice();
            show('capacity-group', true);
            el('capacity').required = true;
            if (el('capacity').value === '' && Number(data.power_capacity_kw) > 0) {
                el('capacity').value = String(data.power_capacity_kw);
            }
            el('capacity-source').textContent = data.power_capacity_source
                ? `Current effective limit: ${data.power_capacity} from ${data.power_capacity_source}. Change it for this run if it is not this device’s limit.`
                : 'Enter this device’s power limit for this run.';
            show('soc-min-group', data.is_storage && missing(data.soc_min));
            const previousSocSource = el('soc-source').value;
            el('soc-source').replaceChildren();
            show('soc-source', data.soc_sensors.length > 0);
            addOption(el('soc-source'), '', 'Choose an existing SoC reading');
            for (const sensor of data.soc_sensors) {
                addOption(el('soc-source'), sensor.id, `${sensor.name}: ${sensor.value} ${sensor.unit} at ${sensor.event_start} (${sensor.timezone})`);
            }
            el('soc-source').value = previousSocSource;
            if (!data.soc_sensors.length && data.requires_soc && el('soc').value === '' && Number(data.soc_max) > 0) {
                el('soc').value = String(data.soc_max / 2);
                el('soc-unit').value = 'kWh';
                el('soc-assumption').textContent = `Assumed 50% of the ${data.soc_max} kWh maximum. Change this if the current charge is known.`;
                show('soc-assumption', true);
            }
            el('warnings').replaceChildren();
            for (const warning of warnings) {
                const p = document.createElement('p');
                p.className = 'mb-1';
                p.textContent = warning;
                el('warnings').append(p);
            }
            if (!canUseConfiguredPrice) {
                const p = document.createElement('p');
                p.dataset.role = 'price-warning';
                p.className = 'mb-1';
                p.textContent = hasConfiguredPrice
                    ? 'The configured consumption price sensor has no usable prices for this period. Choose another sensor or create demo prices for this run.'
                    : data.price_sensors.length
                        ? 'No consumption price is configured. Choose a price sensor for this run.'
                        : 'No sensors have known prices for this period. A chart may show values that were not yet known at job time. Check the sensor’s data and belief horizon, or add price data and check prerequisites again.';
                el('warnings').append(p);
            }
            const priceEndWarning = document.createElement('p');
            priceEndWarning.dataset.role = 'configured-price-warning';
            priceEndWarning.className = 'mb-1 d-none';
            el('warnings').append(priceEndWarning);
            if (!powers.length) {
                const p = document.createElement('p');
                p.className = 'mb-1';
                p.append('This asset has no power sensor, so it is not supported by this Run schedule dialogue. ');
                if (data.can_create_demo_prices) {
                    const link = document.createElement('a');
                    link.href = config.newSensorUrl;
                    link.textContent = 'Add a power sensor';
                    p.append(link, ' to this asset to use it.');
                } else p.append('Ask someone who can edit this asset to add a power sensor.');
                el('warnings').append(p);
            }
            if (missing(data.power_capacity)) {
                const p = document.createElement('p');
                p.dataset.role = 'capacity-warning';
                p.className = 'mb-1';
                p.textContent = 'No power capacity is configured. Enter the device’s power limit for this run.';
                el('warnings').append(p);
            }
            if (data.requires_soc) {
                const p = document.createElement('p');
                p.dataset.role = 'soc-warning';
                p.className = 'mb-1';
                p.textContent = 'A starting state of charge is required for this storage asset. Choose an existing SoC reading or enter a value before running.';
                el('warnings').append(p);
            }
            if (data.is_storage && missing(data.soc_min)) {
                const p = document.createElement('p');
                p.dataset.role = 'soc-min-warning';
                p.className = 'mb-1';
                p.textContent = 'This storage asset has no minimum state of charge. Confirm a lower bound, such as 0 kWh, for this run.';
                el('warnings').append(p);
            }
            const ageWarning = document.createElement('p');
            ageWarning.dataset.role = 'soc-age-warning';
            ageWarning.className = 'mb-1 d-none';
            el('warnings').append(ageWarning);
            const hasWarnings = updateWarnings();
            show('retry', true);
            notify(hasWarnings ? 'Prerequisites checked. Review the notes before running.' : 'Prerequisites checked.', 'info');
        } catch (error) {
            if (currentGeneration !== generation || error.name === 'AbortError') return;
            notify(`Could not check prerequisites: ${error.message}`, 'error');
            show('retry', true);
        } finally {
            if (currentGeneration === generation) {
                loading = false;
                updateReady();
            }
        }
    }
    root.addEventListener('show.bs.modal', () => {
        if (!el('start').value) {
            const date = new Date();
            date.setHours(date.getHours(), 0, 0, 0);
            const local = new Date(date.getTime() - date.getTimezoneOffset() * 60000);
            el('start').value = local.toISOString().slice(0, 16);
        }
        el('timezone').textContent = `Times use your browser timezone: ${Intl.DateTimeFormat().resolvedOptions().timeZone}. Duration is elapsed hours, including across daylight-saving changes.`;
        lookup();
    });
    for (const name of ['start', 'duration']) {
        el(name).addEventListener('change', lookup);
        el(name).addEventListener('input', updateReady);
    }
    for (const name of ['price', 'capacity', 'soc-source']) el(name).addEventListener('change', () => {
        if (name === 'price') {
            demoChosen = el('price').value === '__create_demo__';
            updateSelectedPrice();
        }
        updateReady();
    });
    el('capacity').addEventListener('input', updateReady);
    el('soc-min').addEventListener('input', updateReady);
    el('soc').addEventListener('input', updateReady);
    el('retry').addEventListener('click', event => {
        event.preventDefault();
        lookup();
    });
    el('shorten-to-prices').addEventListener('click', () => {
        el('duration').value = String(hoursWithKnownPrices());
        lookup();
    });
    el('demo-price').addEventListener('click', async () => {
        loading = true;
        updateReady();
        try {
            const range = period();
            if (new Date(range.end) - new Date(range.start) > 31 * 86400000) {
                throw new Error('Demo prices can cover at most 31 days.');
            }
            notify('Creating a demo price sensor and prices for this period…');
            const profile = el('demo-profile').value;
            const first = new Date(range.start);
            first.setUTCMinutes(0, 0, 0);
            const values = [];
            const dutchHour = new Intl.DateTimeFormat('en-GB', {hour: 'numeric', hourCycle: 'h23', timeZone: 'Europe/Amsterdam'});
            for (let time = first.getTime(); time < new Date(range.end).getTime(); time += 3600000) {
                values.push(profile === 'uniform' ? 100 : demoDayPrices[Number(dutchHour.format(new Date(time)))]);
            }
            const candidatesUrl = new URL(config.sensorsApiUrl, window.location.origin);
            candidatesUrl.searchParams.set('asset', String(config.assetId));
            candidatesUrl.searchParams.set('unit', 'EUR/MWh');
            candidatesUrl.searchParams.set('filter', 'Demo electricity price');
            const candidatesResponse = await jsonResponse(await fetch(candidatesUrl));
            const candidates = Array.isArray(candidatesResponse) ? candidatesResponse : candidatesResponse.data || [];
            let sensor = candidates.find(item => {
                const attributes = parseConfig(item.attributes) || {};
                return item.generic_asset_id === config.assetId && attributes.demo_data === true &&
                    String(attributes.demo_profile).replaceAll('_', '-') === profile;
            });
            if (!sensor) {
                sensor = await jsonResponse(await fetch(config.sensorsApiUrl, {
                    method: 'POST', headers: apiJsonHeaders,
                    body: JSON.stringify({name: `Demo electricity price (${profile === 'uniform' ? 'Uniform' : 'NL October Day'})`,
                        generic_asset_id: config.assetId, unit: 'EUR/MWh', event_resolution: 'PT1H',
                        attributes: JSON.stringify({demo_data: true, demo_profile: profile})})
                }));
            }
            const ingestionResponse = await fetch(`${config.sensorsApiUrl}/${sensor.id}/data`, {
                method: 'POST', headers: apiJsonHeaders,
                body: JSON.stringify({start: first.toISOString(), duration: `PT${values.length}H`, unit: 'EUR/MWh', values})
            });
            const ingestion = await jsonResponse(ingestionResponse);
            if (ingestionResponse.status === 202 && ingestion.job) {
                notify('Demo price data queued. Waiting for ingestion…');
                let finished = false;
                for (let attempt = 0; attempt < 100; attempt++) {
                    await new Promise(resolve => setTimeout(resolve, 3000));
                    const response = await fetch(`${config.jobsUrl}/${encodeURIComponent(ingestion.job)}`);
                    await jsonResponse(response);
                    if (response.status === 200) { finished = true; break; }
                }
                if (!finished) throw new Error('Demo price ingestion is still running. Check the Jobs page before trying again.');
            }
            sensor.url = `/sensors/${sensor.id}`;
            notify(`Demo price sensor ${sensor.name} (ID: ${sensor.id}) is ready.`, 'success');
            await lookup();
            if (!options || options.consumption_price_sensor?.id === sensor.id) return;
            if (!options.price_sensors.some(item => item.id === sensor.id)) {
                options.price_sensors.push(sensor);
                addOption(el('price'), sensor.id, `${sensor.name} (${sensor.unit}, ID: ${sensor.id})`);
            }
            el('price').value = String(sensor.id);
            updateSelectedPrice();
            updateReady();
        } catch (error) {
            notify(`Could not create demo prices: ${error.message}`, 'error');
        } finally {
            loading = false;
            updateReady();
        }
    });
    el('form').addEventListener('submit', async event => {
        event.preventDefault();
        if (el('run').disabled || !el('form').reportValidity()) return;
        running = true;
        el('inputs').disabled = true;
        show('results', false);
        show('save-group', false);
        savedChoices = null;
        updateReady();
        try {
            const range = period();
            const sensor = options.power_sensors[0];
            const model = {sensor: sensor.id};
            const choices = {};
            const payload = {start: range.start, duration: range.duration, 'force-new-job-creation': el('force').checked};
            const price = selectedPrice();
            if (price) {
                choices.consumption_price_sensor = price.id;
                payload['flex-context'] = {'consumption-price': {sensor: choices.consumption_price_sensor}};
            }
            if (missing(options.power_capacity_kw) || Number(el('capacity').value) !== Number(options.power_capacity_kw)) {
                choices.power_capacity = `${Number(el('capacity').value)} kW`;
                model['power-capacity'] = choices.power_capacity;
            }
            if (options.is_storage && missing(options.soc_min)) {
                choices.soc_min = `${Number(el('soc-min').value)} kWh`;
                model['soc-min'] = choices.soc_min;
            }
            const soc = selectedSoc();
            if (soc) {
                if (soc.sensor_usable) {
                    model['state-of-charge'] = {sensor: soc.id, 'exclude-source-types': ['scheduler']};
                    if (!options.configured_soc_sensor) choices.state_of_charge_sensor = soc.id;
                } else {
                    model['soc-at-start'] = `${soc.value} ${soc.unit}`;
                }
            }
            else if (el('soc').value !== '') model['soc-at-start'] = `${Number(el('soc').value)} ${el('soc-unit').value}`;
            payload['flex-model'] = [model];
            notify('Queuing schedule…');
            const job = await jsonResponse(await fetch(config.triggerUrl, {
                method: 'POST', headers: apiJsonHeaders, body: JSON.stringify(payload)
            }));
            const jobId = job.job || job.schedule;
            if (!jobId) throw new Error('The scheduling response did not contain a job ID.');
            notify('Schedule queued. Waiting for execution…');
            for (let attempt = 0; attempt < 100; attempt++) {
                await new Promise(resolve => setTimeout(resolve, 3000));
                const response = await fetch(`${config.jobsUrl}/${encodeURIComponent(jobId)}`);
                const status = await jsonResponse(response);
                if (response.status === 200) {
                    notify('Schedule finished. The schedule data is ready.', 'success');
                    const link = document.createElement('a');
                    const url = new URL(sensor.url, window.location.origin);
                    const contextHours = 5 * 3600000;
                    url.searchParams.set('start_time', new Date(new Date(range.start).getTime() - contextHours).toISOString());
                    url.searchParams.set('end_time', new Date(new Date(range.end).getTime() + contextHours).toISOString());
                    link.href = url.toString();
                    link.className = 'btn btn-primary';
                    link.textContent = 'See it here';
                    el('results').replaceChildren(link);
                    show('results', true);
                    if (Object.keys(choices).length && options.can_save) {
                        savedChoices = choices;
                        el('save-summary').replaceChildren(...saveSummaryLines(choices));
                        show('save-group', true);
                    }
                    return;
                }
                notify(status.message || `Schedule ${status.status.toLowerCase()}…`);
            }
            notify('Still waiting for the schedule after five minutes. The job may continue in the background; check the Jobs page before submitting again.', 'error');
        } catch (error) {
            notify(`Scheduling failed: ${error.message}`, 'error');
        } finally {
            running = false;
            el('inputs').disabled = false;
            updateReady();
        }
    });
    el('save').addEventListener('click', async () => {
        if (!savedChoices) return;
        el('save').disabled = true;
        try {
            const asset = await jsonResponse(await fetch(config.assetApiUrl));
            const context = parseConfig(asset.flex_context);
            const model = parseConfig(asset.flex_model);
            if (savedChoices.consumption_price_sensor) context['consumption-price'] = {sensor: savedChoices.consumption_price_sensor};
            if (savedChoices.power_capacity) model['power-capacity'] = savedChoices.power_capacity;
            if (savedChoices.soc_min) model['soc-min'] = savedChoices.soc_min;
            if (savedChoices.state_of_charge_sensor) model['state-of-charge'] = {sensor: savedChoices.state_of_charge_sensor};
            const changes = {};
            if (savedChoices.consumption_price_sensor) changes.flex_context = JSON.stringify(context);
            if (savedChoices.power_capacity || savedChoices.soc_min || savedChoices.state_of_charge_sensor) changes.flex_model = JSON.stringify(model);
            await jsonResponse(await fetch(config.assetApiUrl, {
                method: 'PATCH', headers: apiJsonHeaders, body: JSON.stringify(changes)
            }));
            show('save-group', false);
            notify('Defaults saved to the asset’s flex-context and flex-model.', 'success');
            savedChoices = null;
            await lookup();
        } catch (error) {
            notify(`Could not save defaults: ${error.message}`, 'error');
        } finally {
            el('save').disabled = false;
        }
    });
}
