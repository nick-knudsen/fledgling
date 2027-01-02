// Theme: browser/system preference is primary, manual toggle overrides until page reload
function getSystemTheme() {
    return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    updateMapTiles();
}

let lifeList = [];
let allObservations = []; // {name, sci, state, county, countryCode, date}
let listType = "life"; // "life" or "year"
let regionNames = {}; // code -> display name, loaded from API
let map = null;
let tileLayer = null;
let markers = {}; // rank -> L.marker
let itinerary = []; // ordered array of hotspot data objects
let resultsMode = "explore"; // "explore" or "plan"
let lastResultsData = null;
let isDragging = false;
let routeLine = null;
let hotspotSearchTimeout = null;
let activeHotspotSearchIndex = -1;
let activeTripId = null;
let seenSpecies = new Set();
let tripDirty = false; // anything unsaved, including new search results
let itineraryDirty = false; // unsaved itinerary edits, which leaving the page would lose
let mockResultsActive = false; // the tour is showing its sample results

// A shared link carries its search in the query string (see "Shareable links")
const LINK_KEYS = ["species", "targets", "region", "country", "state", "county", "lat", "lon", "start", "end"];
const linkParams = new URLSearchParams(window.location.search);
const openedFromLink = LINK_KEYS.some(key => linkParams.has(key));

applyTheme(getSystemTheme());

// Listen for system/browser preference changes (e.g. time-based auto switch)
window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    applyTheme(getSystemTheme());
});

// Manual toggle overrides system preference
document.getElementById("theme-toggle").addEventListener("click", () => {
    const isDark = document.documentElement.getAttribute("data-theme") === "dark";
    applyTheme(isDark ? "light" : "dark");
});

// iOS Safari can scroll the page by touch despite overflow: hidden, so pin the
// body in place while a dialog is open and restore the position on close.
let lockedScrollY = null;

function lockPageScroll() {
    if (lockedScrollY !== null) return;
    lockedScrollY = window.scrollY;
    document.body.style.top = `-${lockedScrollY}px`;
    document.body.classList.add("scroll-locked");
}
function unlockPageScroll() {
    if (lockedScrollY === null || document.querySelector(".help-dialog-overlay.open, .results-map.fullscreen")) return;
    document.body.classList.remove("scroll-locked");
    document.body.style.top = "";
    window.scrollTo(0, lockedScrollY);
    lockedScrollY = null;
}

function openHelpOverlay(id) {
    document.getElementById(id).classList.add("open");
    lockPageScroll();
}
function closeHelpOverlay(id) {
    document.getElementById(id).classList.remove("open");
    unlockPageScroll();
}

// Upload help dialog
document.getElementById("upload-help-btn").addEventListener("click", () => openHelpOverlay("upload-help-overlay"));
document.getElementById("upload-help-close").addEventListener("click", () => closeHelpOverlay("upload-help-overlay"));
document.getElementById("upload-help-overlay").addEventListener("click", (e) => {
    if (e.target === e.currentTarget) closeHelpOverlay("upload-help-overlay");
});

// Discord dialog
document.getElementById("discord-btn").addEventListener("click", () => openHelpOverlay("discord-overlay"));
document.getElementById("discord-close").addEventListener("click", () => closeHelpOverlay("discord-overlay"));
document.getElementById("discord-overlay").addEventListener("click", (e) => {
    if (e.target === e.currentTarget) closeHelpOverlay("discord-overlay");
});

// Learn More dialog
let learnMoreRendered = false;
document.getElementById("learn-more-btn").addEventListener("click", () => {
    openHelpOverlay("learn-more-overlay");
    if (!learnMoreRendered && typeof renderMathInElement === "function") {
        renderMathInElement(document.getElementById("learn-more-overlay"), { delimiters: [{ left: "$$", right: "$$", display: true }, { left: "$", right: "$", display: false }] });
        learnMoreRendered = true;
    }
});
document.getElementById("learn-more-close").addEventListener("click", () => closeHelpOverlay("learn-more-overlay"));
document.getElementById("learn-more-overlay").addEventListener("click", (e) => {
    if (e.target === e.currentTarget) closeHelpOverlay("learn-more-overlay");
});

// Save trip dialog
document.getElementById("save-trip-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const name = document.getElementById("save-trip-name").value.trim();
    if (!name) return;
    closeHelpOverlay("save-trip-overlay");
    saveCurrentTrip(name);
});
document.getElementById("save-trip-cancel").addEventListener("click", () => closeHelpOverlay("save-trip-overlay"));
document.getElementById("save-trip-overlay").addEventListener("click", (e) => {
    if (e.target === e.currentTarget) closeHelpOverlay("save-trip-overlay");
});

// Sidebar trip selector dropdown
const tripSelectDisplay = document.getElementById("trip-select-display");
const tripSelectDropdown = document.getElementById("trip-select-dropdown");
const tripSaveBtn = document.getElementById("trip-save-btn");

function markTripDirty() {
    tripDirty = true;
    tripSaveBtn.disabled = false;
}

function markItineraryDirty() {
    itineraryDirty = true;
    markTripDirty();
}

function clearTripDirty() {
    tripDirty = false;
    itineraryDirty = false;
    tripSaveBtn.disabled = true;
}

window.addEventListener("beforeunload", (e) => {
    // An emptied new trip has nothing to lose.
    if (!itineraryDirty || (!activeTripId && itinerary.length === 0)) return;
    e.preventDefault();
    e.returnValue = ""; // older browsers need this to show the prompt
});

tripSaveBtn.disabled = true;
tripSaveBtn.addEventListener("click", () => {
    if (!tripDirty) return;
    if (activeTripId) {
        updateActiveTripState();
        clearTripDirty();
    } else {
        if (!lastResultsData) return;
        showSaveTripDialog(); // saveCurrentTrip marks the trip clean, so cancelling keeps it unsaved
    }
});

tripSelectDisplay.addEventListener("click", (e) => {
    e.stopPropagation();
    const wasOpen = tripSelectDropdown.classList.contains("open");
    tripSelectDropdown.classList.toggle("open");
    if (!wasOpen) {
        populateTripSelect();
        const closeHandler = () => { tripSelectDropdown.classList.remove("open"); document.removeEventListener("click", closeHandler); };
        setTimeout(() => document.addEventListener("click", closeHandler), 0);
    }
});

function populateTripSelect() {
    const trips = getSavedTrips();
    let html = `<div class="trip-select-item${!activeTripId ? " selected" : ""}" data-action="new">New Trip</div>`;
    trips.forEach(t => {
        const selected = activeTripId === t.id ? " selected" : "";
        html += `<div class="trip-select-item${selected}" data-trip-id="${t.id}">
            <span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${t.name}</span>
            <button class="trip-select-delete" data-trip-id="${t.id}" title="Delete trip">&times;</button>
        </div>`;
    });
    tripSelectDropdown.innerHTML = html;

    tripSelectDropdown.querySelectorAll(".trip-select-item").forEach(item => {
        item.addEventListener("click", (e) => {
            if (e.target.closest(".trip-select-delete")) return;
            e.stopPropagation();
            tripSelectDropdown.classList.remove("open");
            if (item.dataset.action === "new") {
                if (activeTripId) unloadTrip();
            } else {
                loadTrip(item.dataset.tripId);
            }
            updateTripSelectDisplay();
        });
    });

    tripSelectDropdown.querySelectorAll(".trip-select-delete").forEach(btn => {
        btn.addEventListener("click", (e) => {
            e.stopPropagation();
            deleteTripFromStorage(btn.dataset.tripId);
            populateTripSelect();
            updateTripSelectDisplay();
        });
    });
}

function updateTripSelectDisplay() {
    if (activeTripId) {
        const trip = getSavedTrips().find(t => t.id === activeTripId);
        tripSelectDisplay.textContent = trip ? trip.name : "New Trip";
    } else {
        tripSelectDisplay.textContent = "New Trip";
    }
}

// ── Saved Trips ──

function getSavedTrips() {
    try { return JSON.parse(localStorage.getItem("saved-trips")) || []; }
    catch { return []; }
}

function saveTripToStorage(trip) {
    const trips = getSavedTrips();
    const idx = trips.findIndex(t => t.id === trip.id);
    if (idx >= 0) trips[idx] = trip;
    else trips.push(trip);
    localStorage.setItem("saved-trips", JSON.stringify(trips));
}

function deleteTripFromStorage(tripId) {
    const trips = getSavedTrips().filter(t => t.id !== tripId);
    localStorage.setItem("saved-trips", JSON.stringify(trips));
    if (activeTripId === tripId) unloadTrip();
}

function buildTripSnapshot(name) {
    return {
        // Browsers leave randomUUID out over plain http, as when testing on a phone
        id: crypto.randomUUID?.() ?? String(Date.now()),
        name,
        createdAt: new Date().toISOString(),
        updatedAt: new Date().toISOString(),
        searchParams: {
            targetMode,
            lifelistSource,
            listType,
            searchMode,
            locationName,
            lastRequestBody: structuredClone(lastRequestBody),
        },
        lifeList: [...lifeList],
        selectedSpeciesList: structuredClone(selectedSpeciesList),
        resultsData: structuredClone(lastResultsData),
        itinerary: structuredClone(itinerary),
        seenSpecies: [...seenSpecies],
    };
}

function updateActiveTripState() {
    if (!activeTripId) return;
    const trips = getSavedTrips();
    const trip = trips.find(t => t.id === activeTripId);
    if (!trip) return;
    trip.itinerary = structuredClone(itinerary);
    trip.seenSpecies = [...seenSpecies];
    trip.searchParams.lastRequestBody = structuredClone(lastRequestBody); // changes on re-optimizing
    trip.updatedAt = new Date().toISOString();
    if (lastResultsData) trip.resultsData = structuredClone(lastResultsData);
    localStorage.setItem("saved-trips", JSON.stringify(trips));
}

function loadTrip(tripId) {
    const trip = getSavedTrips().find(t => t.id === tripId);
    if (!trip) return;
    clearTripDirty();
    activeTripId = trip.id;
    targetMode = trip.searchParams.targetMode;
    lifelistSource = trip.searchParams.lifelistSource;
    listType = trip.searchParams.listType;
    searchMode = trip.searchParams.searchMode;
    lastRequestBody = structuredClone(trip.searchParams.lastRequestBody);
    lifeList = [...(trip.lifeList || [])];
    selectedSpeciesList = structuredClone(trip.selectedSpeciesList || []);
    itinerary = structuredClone(trip.itinerary || []);
    seenSpecies = new Set(trip.seenSpecies || []);
    lastResultsData = structuredClone(trip.resultsData);
    excludedLocalityIds = lastRequestBody?.exclude_locality_ids || [];
    resultsMode = "plan";
    setPageQuery(buildSearchQuery({
        ...trip.searchParams,
        destName: trip.resultsData?.route?.destination?.name,
        body: lastRequestBody,
        speciesCodes: selectedSpeciesList.map(sp => sp.speciesCode),
    }));
    applySidebarFromTrip(trip);
    lockSidebar();
    updateTripSelectDisplay();
    loadRecentSightings([...(lastResultsData?.hotspots || []), ...itinerary]);
    renderResults(lastResultsData);
}

function unloadTrip() {
    activeTripId = null;
    seenSpecies.clear();
    clearTripDirty();
    unlockSidebar();
    updateTripSelectDisplay();
    renderResultsView();
}

function applySidebarFromTrip(trip) {
    const body = trip.searchParams.lastRequestBody;
    if (!body) return;

    // Target mode
    document.querySelectorAll(".target-mode-btn").forEach(b => {
        b.classList.toggle("active", b.dataset.mode === trip.searchParams.targetMode);
    });
    document.getElementById("target-search-inputs").style.display = trip.searchParams.targetMode === "search" ? "" : "none";
    document.getElementById("target-lifelist-inputs").style.display = trip.searchParams.targetMode === "lifelist" ? "" : "none";

    // Life list source
    document.querySelectorAll(".lifelist-source-btn").forEach(b => {
        b.classList.toggle("active", b.dataset.source === trip.searchParams.lifelistSource);
    });
    document.getElementById("lifelist-upload-inputs").style.display = trip.searchParams.lifelistSource === "upload" ? "" : "none";
    document.getElementById("lifelist-fresh-inputs").style.display = trip.searchParams.lifelistSource === "fresh" ? "" : "none";

    // List type
    document.querySelectorAll(".list-type-btn").forEach(b => {
        b.classList.toggle("active", b.dataset.type === trip.searchParams.listType);
    });

    // Search mode
    document.querySelectorAll(".search-mode-btn").forEach(b => {
        b.classList.toggle("active", b.dataset.mode === trip.searchParams.searchMode);
    });
    document.getElementById("region-inputs").style.display = trip.searchParams.searchMode === "region" ? "" : "none";
    document.getElementById("driving-inputs").style.display = trip.searchParams.searchMode === "driving" ? "" : "none";

    // Search area
    if (trip.searchParams.searchMode === "driving") {
        restoreDrivingArea(body, trip.searchParams.locationName, trip.resultsData?.route?.destination?.name);
    } else {
        restoreRegionArea(body);
    }

    // Dates
    if (body.start_date) {
        const [, sm, sd] = body.start_date.split("-").map(Number);
        document.getElementById("start-month").value = sm;
        document.getElementById("start-month").dispatchEvent(new Event("change"));
        document.getElementById("start-day").value = sd;
    }
    if (body.end_date) {
        const [, em, ed] = body.end_date.split("-").map(Number);
        document.getElementById("end-month").value = em;
        document.getElementById("end-month").dispatchEvent(new Event("change"));
        document.getElementById("end-day").value = ed;
    }

    // Confidence (trips saved before this setting existed used 90%)
    setConfidence(body.confidence || DEFAULT_CONFIDENCE);
    setDataSettings(body);

    // File status hint for uploaded life list
    if (trip.searchParams.lifelistSource === "upload" && trip.lifeList?.length > 0) {
        const fileStatus = document.getElementById("file-status");
        if (fileStatus) {
            fileStatus.textContent = `${trip.lifeList.length} species on your life list (from saved trip)`;
            fileStatus.className = "form-hint loaded";
        }
    }

    // Species chips for search mode
    if (trip.searchParams.targetMode === "search" && trip.selectedSpeciesList?.length > 0) {
        const chipsEl = document.getElementById("species-chips");
        if (chipsEl) {
            chipsEl.innerHTML = trip.selectedSpeciesList.map(sp =>
                `<span class="species-chip">${sp.comName}</span>`
            ).join("");
        }
    }

    // Optimize button text
    const btn = document.getElementById("optimize-btn");
    btn.disabled = false;
    btn.textContent = "Re-optimize Trip";
}

// Select the regions a saved search covered, so re-optimizing searches them again.
function restoreRegionArea(body) {
    const countyPairs = body.state_counties || [];
    // County searches don't record a country, so look it up
    const countries = body.countries || (body.country ? [body.country] : Object.keys(searchAreas).filter(c =>
        countyPairs.some(({ state, county }) => searchAreas[c][state]?.includes(county))));
    selectedCountries = new Set(countries);
    selectedMajorRegion = body.major_region || null;
    selectedStates = new Set(body.states || countyPairs.map(p => p.state));
    selectedCounties = new Set(countyPairs.map(p => `${p.state}|${p.county}`));
    // Until the region lists load, the selections are enough to search with.
    // This runs again when they arrive.
    if (Object.keys(searchAreas).length === 0) return;
    populateMultiSelect("country", Object.keys(searchAreas).sort(), selectedCountries, onCountryChange);
    updateMultiSelectDisplay("country", selectedCountries, "World (all countries)");
    refreshStateDropdown();
    refreshCountyDropdown();
}

function restoreDrivingArea(body, name, destinationName) {
    if (body.origin_lat != null && body.destination_lat != null) {
        // Along a route
        setDrivingKind("route");
        centerLat = body.origin_lat;
        centerLon = body.origin_lon;
        destLat = body.destination_lat;
        destLon = body.destination_lon;
        locationName = name || null;
        locationInput.value = locationName || `${centerLat.toFixed(4)}, ${centerLon.toFixed(4)}`;
        destName = destinationName || `${destLat.toFixed(4)}, ${destLon.toFixed(4)}`;
        destinationInput.value = destName;
        document.getElementById("route-extra-minutes").value = body.extra_minutes;
        routeExcluded = [...(body.exclude_locality_ids || [])];
        return;
    }
    setDrivingKind("location");
    if (body.center_lat == null || body.center_lon == null) return;
    centerLat = body.center_lat;
    centerLon = body.center_lon;
    const coordinates = `${centerLat.toFixed(4)}, ${centerLon.toFixed(4)}`;
    // Older trips didn't save a name
    locationName = name && name !== CURRENT_LOCATION_LABEL ? name : null;
    locationInput.value = locationName || coordinates;
    document.getElementById("max-driving-minutes").value = body.max_driving_minutes;
}

function lockSidebar() {
    const sidebar = document.querySelector(".sidebar");
    const skip = new Set(["optimize-btn", "theme-toggle", "upload-help-btn", "learn-more-btn", "tour-help-btn", "discord-btn", "trip-select-display", "trip-save-btn"]);
    sidebar.querySelectorAll("input, select, button, .multi-select-display, .trip-select-display").forEach(el => {
        if (skip.has(el.id) || el.classList.contains("tour-help-btn") || el.classList.contains("sidebar-toggle")) return;
        el.disabled = true;
        el.style.opacity = "0.5";
        el.style.pointerEvents = "none";
    });
    // Keep optimize button active for re-optimization
    const btn = document.getElementById("optimize-btn");
    btn.disabled = false;
    btn.style.opacity = "";
    btn.style.pointerEvents = "";
}

function unlockSidebar() {
    const sidebar = document.querySelector(".sidebar");
    sidebar.querySelectorAll("input, select, button, .multi-select-display, .trip-select-display").forEach(el => {
        el.disabled = false;
        el.style.opacity = "";
        el.style.pointerEvents = "";
    });
    updateOptimizeBtn();
}

function saveCurrentTrip(name) {
    const trip = buildTripSnapshot(name);
    activeTripId = trip.id;
    saveTripToStorage(trip);
    clearTripDirty();
    applySidebarFromTrip(trip);
    lockSidebar();
    updateTripSelectDisplay();
    renderResultsView();
}

function showSaveTripDialog() {
    const input = document.getElementById("save-trip-name");
    input.value = "";
    openHelpOverlay("save-trip-overlay");
    setTimeout(() => input.focus(), 50);
}

function toggleSeenSpecies(commonName) {
    if (seenSpecies.has(commonName)) seenSpecies.delete(commonName);
    else seenSpecies.add(commonName);
    markItineraryDirty();
    renderResultsView();
    updateMap();
}

const tileSets = {
    light: {
        url: "https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",
        attribution: '&copy; OpenStreetMap contributors',
    },
    dark: {
        // Carto tile key is meant to be client-visible; access is restricted by
        // domain in the Carto dashboard, not by keeping this value secret.
        url: "https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png?key=cb1_2kob_1_fd7cfd03b02806759e38e7f3",
        attribution: '&copy; OpenStreetMap contributors &copy; CARTO',
    },
};

function updateMapTiles() {
    if (!map || !tileLayer) return;
    const theme = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
    tileLayer.setUrl(tileSets[theme].url);
}

// Target species mode toggle (search / lifelist)
let targetMode = "lifelist"; // "search" or "lifelist"
let lifelistSource = "fresh"; // "upload" or "fresh"

function updateOptimizeBtn() {
    const btn = document.getElementById("optimize-btn");
    btn.textContent = "Find Hotspots";

    let targetsOk;
    if (targetMode === "search") {
        targetsOk = selectedSpeciesList.length > 0;
    } else if (lifelistSource === "fresh") {
        targetsOk = true;
    } else {
        targetsOk = allObservations.length > 0;
    }

    if (searchMode === "driving" && drivingKind === "route") {
        const extra = parseInt(document.getElementById("route-extra-minutes").value);
        const routeOk = centerLat != null && destLat != null && extra > 0;
        btn.disabled = !(targetsOk && routeOk);
    } else if (searchMode === "driving") {
        const maxMin = parseInt(document.getElementById("max-driving-minutes").value);
        const drivingOk = centerLat != null && centerLon != null && maxMin > 0;
        btn.disabled = !(targetsOk && drivingOk);
    } else {
        btn.disabled = !targetsOk;
    }
}

document.querySelectorAll(".target-mode-btn").forEach(btn => {
    btn.addEventListener("click", () => {
        document.querySelectorAll(".target-mode-btn").forEach(b => b.classList.remove("active"));
        btn.classList.add("active");
        targetMode = btn.dataset.mode;
        document.getElementById("target-search-inputs").style.display = targetMode === "search" ? "" : "none";
        document.getElementById("target-lifelist-inputs").style.display = targetMode === "lifelist" ? "" : "none";
        updateOptimizeBtn();
    });
});

// Lifelist source toggle (upload / fresh)
document.querySelectorAll(".lifelist-source-btn").forEach(btn => {
    btn.addEventListener("click", () => {
        document.querySelectorAll(".lifelist-source-btn").forEach(b => b.classList.remove("active"));
        btn.classList.add("active");
        lifelistSource = btn.dataset.source;
        document.getElementById("lifelist-upload-inputs").style.display = lifelistSource === "upload" ? "" : "none";
        document.getElementById("lifelist-fresh-inputs").style.display = lifelistSource === "fresh" ? "" : "none";
        updateOptimizeBtn();
    });
});

// List type toggle (life / year)
document.querySelectorAll(".list-type-btn").forEach(btn => {
    btn.addEventListener("click", () => {
        document.querySelectorAll(".list-type-btn").forEach(b => b.classList.remove("active"));
        btn.classList.add("active");
        listType = btn.dataset.type;
        if (allObservations.length > 0) updateLifeList();
    });
});

// Month/day date selects
const monthNames = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const daysInMonth = [31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];

function populateDateSelects(prefix, month, day) {
    const monthSel = document.getElementById(`${prefix}-month`);
    const daySel = document.getElementById(`${prefix}-day`);

    monthNames.forEach((name, i) => {
        const opt = document.createElement("option");
        opt.value = i + 1;
        opt.textContent = name;
        monthSel.appendChild(opt);
    });
    monthSel.value = month;

    function updateDays() {
        const m = parseInt(monthSel.value);
        const maxDay = daysInMonth[m - 1];
        const curDay = parseInt(daySel.value) || day;
        daySel.innerHTML = "";
        for (let d = 1; d <= maxDay; d++) {
            const opt = document.createElement("option");
            opt.value = d;
            opt.textContent = d;
            daySel.appendChild(opt);
        }
        daySel.value = Math.min(curDay, maxDay);
    }

    monthSel.addEventListener("change", updateDays);
    updateDays();
}

const today = new Date();
const nextWeek = new Date(today);
nextWeek.setDate(today.getDate() + 7);
populateDateSelects("start", today.getMonth() + 1, today.getDate());
populateDateSelects("end", nextWeek.getMonth() + 1, nextWeek.getDate());

function getDateValue(prefix) {
    const m = document.getElementById(`${prefix}-month`).value;
    const d = document.getElementById(`${prefix}-day`).value;
    // Use 2024 (leap year) so Feb 29 is valid
    return `2024-${String(m).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
}

// Load reference data
fetch("/api/region-names")
    .then(r => r.json())
    .then(data => { regionNames = data; });

let searchMode = "region"; // "region" or "driving"
// Under driving time: "location" (within a drive of one place) or "route"
// (birding stops on the way from one place to another).
let drivingKind = "location";
let destLat = null;
let destLon = null;
let destName = null;
let centerLat = null;
let centerLon = null;
let locationName = null;
// What earlier versions saved and linked as the name of the browser's location
const CURRENT_LOCATION_LABEL = "Current location";
let nominatimTimeout = null;
let activeLocationIndex = -1;

let searchAreas = {}; // country -> { state -> [counties] }
let areaRegionIndex = null;
let majorRegions = []; // {code, name, members}, where members are country and state codes
let selectedMajorRegion = null; // a code; never set together with countries
let selectedCountries = new Set();
let selectedStates = new Set();
let selectedCounties = new Set();

// Without them (an older database, a failed request) the other regions still work
const majorRegionsReady = fetch("/api/major-regions")
    .then(r => r.ok ? r.json() : [])
    .catch(() => []);

const searchAreasReady = Promise.all([fetch("/api/search-areas").then(r => r.json()), majorRegionsReady])
    .then(([data, major]) => {
        searchAreas = data;
        majorRegions = major;
        areaRegionIndex = buildRegionIndex(data, regionNames);
        populateMultiSelect("country", Object.keys(data).sort(), selectedCountries, onCountryChange);
        refreshStateDropdown();
        refreshCountyDropdown();
        // A trip was loaded before the region lists were
        if (activeTripId && searchMode === "region" && lastRequestBody) restoreRegionArea(lastRequestBody);
    });

function onCountryChange() {
    selectedMajorRegion = null;
    document.querySelectorAll("#country-dropdown .major-region-item").forEach(el => el.classList.remove("selected"));
    updateMultiSelectDisplay("country", selectedCountries, "World (all countries)");
    selectedStates.clear();
    selectedCounties.clear();
    refreshStateDropdown();
    refreshCountyDropdown();
}

function onStateChange() {
    selectedCounties.clear();
    refreshCountyDropdown();
}

function getVisibleStates() {
    const countries = selectedCountries.size > 0 ? [...selectedCountries] : Object.keys(searchAreas);
    const states = [];
    for (const c of countries) {
        if (searchAreas[c]) states.push(...Object.keys(searchAreas[c]));
    }
    return states.sort();
}

function getVisibleCounties() {
    const countries = selectedCountries.size > 0 ? [...selectedCountries] : Object.keys(searchAreas);
    const states = selectedStates.size > 0 ? [...selectedStates] : null;
    const counties = [];
    for (const c of countries) {
        if (!searchAreas[c]) continue;
        for (const [st, cts] of Object.entries(searchAreas[c])) {
            if (states && !states.includes(st)) continue;
            for (const county of cts) {
                if (county != null) counties.push(`${st}|${county}`);
            }
        }
    }
    return counties.sort((a, b) => a.split("|")[1].localeCompare(b.split("|")[1]));
}

function refreshStateDropdown() {
    const container = document.getElementById("state-select");
    if (selectedCountries.size === 0) {
        container.style.display = "none";
        populateMultiSelect("state", [], selectedStates, onStateChange);
    } else {
        const states = getVisibleStates();
        if (states.length <= 1) {
            container.style.display = "none";
            selectedStates.clear();
            if (states.length === 1) selectedStates.add(states[0]);
            populateMultiSelect("state", [], selectedStates, onStateChange);
        } else {
            container.style.display = "";
            populateMultiSelect("state", states, selectedStates, onStateChange);
            updateMultiSelectDisplay("state", selectedStates, "All states/provinces");
        }
    }
}

function refreshCountyDropdown() {
    const container = document.getElementById("county-select");
    if (selectedStates.size === 0) {
        container.style.display = "none";
        populateMultiSelect("county", [], selectedCounties, () => {});
    } else {
        const counties = getVisibleCounties();
        if (counties.length === 0) {
            container.style.display = "none";
            populateMultiSelect("county", [], selectedCounties, () => {});
        } else {
            container.style.display = "";
            populateMultiSelect("county", counties, selectedCounties, () => {
                updateMultiSelectDisplay("county", selectedCounties, "All counties");
            });
            updateMultiSelectDisplay("county", selectedCounties, "All counties");
        }
    }
}

let multiSelectActive = {}; // id -> boolean

function countyDisplayName(val, allItems) {
    const [state, county] = val.split("|");
    const dupes = allItems.filter(v => v.split("|")[1] === county);
    return dupes.length > 1 ? `${county} (${regionName(state)})` : county;
}

function populateMultiSelect(id, items, selectedSet, onChange) {
    if (!Array.isArray(items)) items = [];
    multiSelectActive[id] = false;
    const dropdown = document.getElementById(`${id}-dropdown`);
    dropdown.innerHTML = "";

    const defaultText = id === "county" ? "All counties" : (id === "state" ? "All states/provinces" : "World (all countries)");

    const actions = document.createElement("div");
    actions.className = "multi-select-actions";
    const multiBtn = document.createElement("button");
    multiBtn.textContent = "Select Multiple";
    actions.appendChild(multiBtn);
    const header = document.createElement("div");
    header.className = "multi-select-header";
    header.appendChild(actions);
    dropdown.appendChild(header);

    const subActions = document.createElement("div");
    subActions.className = "multi-select-actions";
    subActions.style.display = "none";
    const selectAllBtn = document.createElement("button");
    selectAllBtn.textContent = "Select All";
    const clearBtn = document.createElement("button");
    clearBtn.textContent = "Clear Selection";
    subActions.appendChild(selectAllBtn);
    subActions.appendChild(clearBtn);
    header.appendChild(subActions);

    multiBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        multiSelectActive[id] = !multiSelectActive[id];
        multiBtn.classList.toggle("active", multiSelectActive[id]);
        subActions.style.display = multiSelectActive[id] ? "" : "none";
    });

    selectAllBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        dropdown.querySelectorAll(".multi-select-item[data-value]").forEach(item => {
            selectedSet.add(item.dataset.value);
            item.classList.add("selected");
        });
        allItem.classList.remove("selected");
        updateMultiSelectDisplay(id, selectedSet, defaultText);
        onChange();
    });

    clearBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        selectedSet.clear();
        dropdown.querySelectorAll(".multi-select-item").forEach(item => {
            item.classList.remove("selected");
        });
        allItem.classList.add("selected");
        updateMultiSelectDisplay(id, selectedSet, defaultText);
        onChange();
    });

    const allItem = document.createElement("div");
    const majorSelected = id === "country" && selectedMajorRegion;
    allItem.className = "multi-select-item" + (selectedSet.size === 0 && !majorSelected ? " selected" : "");
    allItem.innerHTML = `<span>${defaultText}</span><span class="check">✓</span>`;
    allItem.addEventListener("click", (e) => {
        e.stopPropagation();
        selectedSet.clear();
        dropdown.querySelectorAll(".multi-select-item").forEach(el => el.classList.remove("selected"));
        allItem.classList.add("selected");
        updateMultiSelectDisplay(id, selectedSet, defaultText);
        dropdown.scrollTop = 0;
        dropdown.classList.remove("open");
        onChange();
    });
    dropdown.appendChild(allItem);

    if (id === "country" && majorRegions.length > 0) {
        addMultiSelectHeading(dropdown, "Major regions");
        for (const r of majorRegions) {
            const item = document.createElement("div");
            item.className = "multi-select-item major-region-item" + (r.code === selectedMajorRegion ? " selected" : "");
            item.innerHTML = `<span>${r.name}</span><span class="check">✓</span>`;
            item.addEventListener("click", (e) => {
                e.stopPropagation();
                selectAreaRegion({ level: "major", code: r.code });
                dropdown.scrollTop = 0;
                dropdown.classList.remove("open");
            });
            dropdown.appendChild(item);
        }
        addMultiSelectHeading(dropdown, "Countries");
    }

    items.forEach(val => {
        const item = document.createElement("div");
        item.className = "multi-select-item";
        if (selectedSet.has(val)) item.classList.add("selected");
        item.dataset.value = val;
        const label = id === "county" ? countyDisplayName(val, items) : val;
        item.innerHTML = `<span>${label}</span><span class="check">✓</span>`;
        item.addEventListener("click", (e) => {
            e.stopPropagation();
            if (multiSelectActive[id]) {
                if (selectedSet.has(val)) {
                    selectedSet.delete(val);
                    item.classList.remove("selected");
                } else {
                    selectedSet.add(val);
                    item.classList.add("selected");
                }
                allItem.classList.toggle("selected", selectedSet.size === 0);
            } else {
                selectedSet.clear();
                dropdown.querySelectorAll(".multi-select-item").forEach(el => el.classList.remove("selected"));
                selectedSet.add(val);
                item.classList.add("selected");
                dropdown.scrollTop = 0;
                dropdown.classList.remove("open");
            }
            updateMultiSelectDisplay(id, selectedSet, defaultText);
            onChange();
        });
        dropdown.appendChild(item);
    });
}

function addMultiSelectHeading(dropdown, text) {
    const heading = document.createElement("div");
    heading.className = "multi-select-heading";
    heading.textContent = text;
    dropdown.appendChild(heading);
}

function updateMultiSelectDisplay(id, selectedSet, defaultText) {
    const display = document.getElementById(`${id}-display`);
    if (id === "country" && selectedMajorRegion) {
        display.textContent = majorRegions.find(r => r.code === selectedMajorRegion)?.name || selectedMajorRegion;
    } else if (selectedSet.size === 0) {
        display.textContent = defaultText;
    } else if (id === "county") {
        display.textContent = Array.from(selectedSet).map(v => v.split("|")[1]).join(", ");
    } else {
        display.textContent = Array.from(selectedSet).join(", ");
    }
}

// Toggle dropdowns open/closed and close on outside click
for (const id of ["country", "state", "county"]) {
    document.getElementById(`${id}-display`).addEventListener("click", () => {
        // Close other dropdowns
        for (const other of ["country", "state", "county"]) {
            if (other !== id) {
                const otherDd = document.getElementById(`${other}-dropdown`);
                otherDd.scrollTop = 0;
                otherDd.classList.remove("open");
            }
        }
        const dropdown = document.getElementById(`${id}-dropdown`);
        dropdown.classList.toggle("open");
        if (dropdown.classList.contains("open")) {
            const rect = dropdown.getBoundingClientRect();
            dropdown.style.maxHeight = `${window.innerHeight - rect.top - 16}px`;
        }
    });
}

document.addEventListener("click", (e) => {
    for (const id of ["country", "state", "county"]) {
        const select = document.getElementById(`${id}-select`);
        if (!select.contains(e.target)) {
            const dd = document.getElementById(`${id}-dropdown`);
            dd.scrollTop = 0;
            dd.classList.remove("open");
        }
    }
});

// ── Region search (convenience navigation for dropdowns) ─────────────
let scopeRegionIndex = null;
let areaRegionSearchTimeout = null;
let scopeRegionSearchTimeout = null;
let activeAreaRegionIndex = -1;
let activeScopeRegionIndex = -1;

function majorRegionIndex(regions) {
    return regions.map(r => ({ level: "major", code: r.code, name: r.name }));
}

function buildRegionIndex(areas, names) {
    const index = majorRegionIndex(majorRegions);
    for (const [countryCode, states] of Object.entries(areas)) {
        const countryName = names[countryCode] || countryCode;
        index.push({ level: "country", code: countryCode, name: countryName });
        for (const [stateCode, counties] of Object.entries(states)) {
            const stateName = names[stateCode] || stateCode;
            index.push({ level: "state", code: stateCode, name: stateName, countryCode, countryName });
            for (const county of counties) {
                if (!county) continue;
                index.push({ level: "county", name: county, stateCode, stateName, countryCode, countryName });
            }
        }
    }
    return index;
}

function buildScopeRegionIndex() {
    const countries = new Set();
    const states = new Set();
    const countySet = new Set();
    for (const obs of allObservations) {
        if (obs.countryCode) countries.add(obs.countryCode);
        if (obs.state) states.add(obs.state);
        if (obs.county && obs.state) countySet.add(`${obs.state}|${obs.county}`);
    }
    const index = majorRegionIndex(observedMajorRegions());
    for (const code of countries) {
        index.push({ level: "country", code, name: regionNames[code] || code });
    }
    for (const code of states) {
        const countryCode = code.split("-")[0];
        index.push({ level: "state", code, name: regionNames[code] || code, countryCode, countryName: regionNames[countryCode] || countryCode });
    }
    for (const key of countySet) {
        const [stateCode, county] = key.split("|");
        const countryCode = stateCode.split("-")[0];
        index.push({ level: "county", name: county, stateCode, stateName: regionNames[stateCode] || stateCode, countryCode, countryName: regionNames[countryCode] || countryCode });
    }
    return index;
}

const REGION_SEARCH_MIN_LENGTH = 3;
const regionCollator = new Intl.Collator();

function searchRegions(query, index) {
    const q = query.toLowerCase().trim();
    if (q.length < REGION_SEARCH_MIN_LENGTH || !index) return [];
    const results = [];
    for (const item of index) {
        const name = item.name.toLowerCase();
        let score;
        if (name === q) score = -1;
        else if (name.startsWith(q)) score = 0;
        else continue;
        results.push({ ...item, score });
    }
    results.sort((a, b) => {
        if (a.score !== b.score) return a.score - b.score;
        const lo = { major: 0, country: 1, state: 2, county: 3 };
        if (lo[a.level] !== lo[b.level]) return lo[a.level] - lo[b.level];
        return regionCollator.compare(a.name, b.name)
            || regionCollator.compare(regionSearchContext(a), regionSearchContext(b));
    });
    // Show every exact match, however many places share the name
    return results.filter((r, i) => i < 10 || r.score === -1);
}

function regionSearchContext(r) {
    if (r.level === "county") return r.stateName || r.stateCode || "";
    if (r.level === "state") return r.countryName || r.countryCode || "";
    return "";
}

function renderRegionDropdown(dropdown, results, onSelect) {
    dropdown.innerHTML = "";
    if (results.length === 0) { dropdown.classList.remove("open"); return; }
    const items = document.createDocumentFragment();
    results.forEach(r => {
        const item = document.createElement("div");
        item.className = "region-search-item";
        const ctx = regionSearchContext(r);
        const levelLabel = r.level === "major" ? "Major region" : r.level.charAt(0).toUpperCase() + r.level.slice(1);
        item.innerHTML = `<span>${r.name}${ctx ? `<span class="region-context">${ctx}</span>` : ""}</span><span class="region-level">${levelLabel}</span>`;
        item.addEventListener("mousedown", (e) => { e.preventDefault(); onSelect(r); });
        items.appendChild(item);
    });
    dropdown.appendChild(items);
    dropdown.classList.add("open");
    dropdown.scrollTop = 0;
}

function setupRegionSearchKeys(input, dropdown, getActiveIndex, setActiveIndex, onEnterImmediate) {
    input.addEventListener("keydown", (e) => {
        const items = dropdown.querySelectorAll(".region-search-item");
        let idx = getActiveIndex();
        if (e.key === "ArrowDown" && items.length) {
            e.preventDefault();
            idx = Math.min(idx + 1, items.length - 1);
            setActiveIndex(idx);
            items.forEach((el, i) => el.classList.toggle("active", i === idx));
            items[idx].scrollIntoView({ block: "nearest" });
        } else if (e.key === "ArrowUp" && items.length) {
            e.preventDefault();
            idx = Math.max(idx - 1, 0);
            setActiveIndex(idx);
            items.forEach((el, i) => el.classList.toggle("active", i === idx));
            items[idx].scrollIntoView({ block: "nearest" });
        } else if (e.key === "Enter") {
            e.preventDefault();
            if (items.length) {
                const target = idx >= 0 ? idx : 0;
                items[target].dispatchEvent(new MouseEvent("mousedown"));
            } else if (input.value.trim()) {
                onEnterImmediate(input.value.trim());
            }
        }
    });
}

// Area region search
const areaSearchInput = document.getElementById("area-search-input");
const areaSearchDropdown = document.getElementById("area-search-dropdown");

areaSearchInput.addEventListener("input", () => {
    const q = areaSearchInput.value.trim();
    if (q.length < 1) { areaSearchDropdown.classList.remove("open"); return; }
    clearTimeout(areaRegionSearchTimeout);
    areaRegionSearchTimeout = setTimeout(() => {
        if (!areaSearchInput.value.trim()) { areaSearchDropdown.classList.remove("open"); return; }
        activeAreaRegionIndex = -1;
        renderRegionDropdown(areaSearchDropdown, searchRegions(q, areaRegionIndex), (r) => {
            selectAreaRegion(r);
            areaSearchInput.value = "";
            areaSearchDropdown.classList.remove("open");
        });
    }, 150);
});

areaSearchInput.addEventListener("blur", () => {
    setTimeout(() => areaSearchDropdown.classList.remove("open"), 150);
});

setupRegionSearchKeys(areaSearchInput, areaSearchDropdown,
    () => activeAreaRegionIndex, (v) => { activeAreaRegionIndex = v; },
    (q) => {
        const results = searchRegions(q, areaRegionIndex);
        if (results.length) { selectAreaRegion(results[0]); areaSearchInput.value = ""; areaSearchDropdown.classList.remove("open"); }
    });

function selectAreaRegion(region) {
    selectedCountries.clear();
    selectedStates.clear();
    selectedCounties.clear();
    selectedMajorRegion = region.level === "major" ? region.code : null;
    if (region.level === "country") {
        selectedCountries.add(region.code);
    } else if (region.level === "state") {
        selectedCountries.add(region.countryCode);
        selectedStates.add(region.code);
    } else if (region.level === "county") {
        selectedCountries.add(region.countryCode);
        selectedStates.add(region.stateCode);
        selectedCounties.add(`${region.stateCode}|${region.name}`);
    }
    populateMultiSelect("country", Object.keys(searchAreas).sort(), selectedCountries, onCountryChange);
    updateMultiSelectDisplay("country", selectedCountries, "World (all countries)");
    refreshStateDropdown();
    refreshCountyDropdown();
}

// Scope region search
const scopeSearchInput = document.getElementById("scope-search-input");
const scopeSearchDropdown = document.getElementById("scope-search-dropdown");

scopeSearchInput.addEventListener("input", () => {
    const q = scopeSearchInput.value.trim();
    if (q.length < 1) { scopeSearchDropdown.classList.remove("open"); return; }
    clearTimeout(scopeRegionSearchTimeout);
    scopeRegionSearchTimeout = setTimeout(() => {
        if (!scopeSearchInput.value.trim()) { scopeSearchDropdown.classList.remove("open"); return; }
        activeScopeRegionIndex = -1;
        renderRegionDropdown(scopeSearchDropdown, searchRegions(q, scopeRegionIndex), (r) => {
            selectScopeRegion(r);
            scopeSearchInput.value = "";
            scopeSearchDropdown.classList.remove("open");
        });
    }, 150);
});

scopeSearchInput.addEventListener("blur", () => {
    setTimeout(() => scopeSearchDropdown.classList.remove("open"), 150);
});

setupRegionSearchKeys(scopeSearchInput, scopeSearchDropdown,
    () => activeScopeRegionIndex, (v) => { activeScopeRegionIndex = v; },
    (q) => {
        const results = searchRegions(q, scopeRegionIndex);
        if (results.length) { selectScopeRegion(results[0]); scopeSearchInput.value = ""; scopeSearchDropdown.classList.remove("open"); }
    });

function selectScopeRegion(region) {
    const countrySel = document.getElementById("scope-country");
    const stateSel = document.getElementById("scope-state");
    const countySel = document.getElementById("scope-county");

    // Clear all and rebuild incrementally so parent options exist before setting child values
    countrySel.value = "";
    stateSel.value = "";
    countySel.value = "";

    if (region.level === "country" || region.level === "major") {
        populateScopeDropdowns();
        countrySel.value = region.code;
    } else if (region.level === "state") {
        populateScopeDropdowns();
        countrySel.value = region.countryCode || "";
        populateScopeDropdowns();
        stateSel.value = region.code;
    } else if (region.level === "county") {
        populateScopeDropdowns();
        countrySel.value = region.countryCode || "";
        populateScopeDropdowns();
        stateSel.value = region.stateCode || "";
        populateScopeDropdowns();
        countySel.value = region.name;
    }
    populateScopeDropdowns();
    updateLifeList();
}

// Search mode toggle (region / driving)
document.querySelectorAll(".search-mode-btn").forEach(btn => {
    btn.addEventListener("click", () => {
        document.querySelectorAll(".search-mode-btn").forEach(b => b.classList.remove("active"));
        btn.classList.add("active");
        searchMode = btn.dataset.mode;
        document.getElementById("region-inputs").style.display = searchMode === "region" ? "" : "none";
        document.getElementById("driving-inputs").style.display = searchMode === "driving" ? "" : "none";
        updateOptimizeBtn();
    });
});

// Nominatim location search
const locationInput = document.getElementById("location-input");
const locationDropdown = document.getElementById("location-dropdown");

locationInput.addEventListener("input", () => {
    const q = locationInput.value.trim();
    if (q.length < 3) {
        locationDropdown.classList.remove("open");
        return;
    }
    clearTimeout(nominatimTimeout);
    nominatimTimeout = setTimeout(() => fetchLocationSuggestions(q), 300);
});

async function fetchLocationSuggestions(query) {
    try {
        const resp = await fetch(
            `https://nominatim.openstreetmap.org/search?q=${encodeURIComponent(query)}&format=json&limit=5`,
            { headers: { "Accept-Language": "en" } }
        );
        const results = await resp.json();
        renderLocationDropdown(results);
    } catch (err) {
        locationDropdown.classList.remove("open");
    }
}

function renderLocationDropdown(results) {
    locationDropdown.innerHTML = "";
    activeLocationIndex = -1;

    if (results.length === 0) {
        locationDropdown.classList.remove("open");
        return;
    }

    results.forEach((r) => {
        const item = document.createElement("div");
        item.className = "location-dropdown-item";
        item.textContent = r.display_name;
        item.addEventListener("mousedown", (e) => {
            e.preventDefault();
            selectLocation(r);
        });
        locationDropdown.appendChild(item);
    });
    locationDropdown.classList.add("open");
}

function selectLocation(result) {
    centerLat = parseFloat(result.lat);
    centerLon = parseFloat(result.lon);
    locationName = result.display_name;
    locationInput.value = result.display_name;
    locationDropdown.classList.remove("open");
    updateOptimizeBtn();
}

locationInput.addEventListener("keydown", (e) => {
    const items = locationDropdown.querySelectorAll(".location-dropdown-item");
    if (!items.length) return;

    if (e.key === "ArrowDown") {
        e.preventDefault();
        activeLocationIndex = Math.min(activeLocationIndex + 1, items.length - 1);
        items.forEach((el, i) => el.classList.toggle("active", i === activeLocationIndex));
        items[activeLocationIndex].scrollIntoView({ block: "nearest" });
    } else if (e.key === "ArrowUp") {
        e.preventDefault();
        activeLocationIndex = Math.max(activeLocationIndex - 1, 0);
        items.forEach((el, i) => el.classList.toggle("active", i === activeLocationIndex));
        items[activeLocationIndex].scrollIntoView({ block: "nearest" });
    } else if (e.key === "Enter" && activeLocationIndex >= 0) {
        e.preventDefault();
        items[activeLocationIndex].dispatchEvent(new MouseEvent("mousedown"));
    }
});

document.getElementById("use-my-location").addEventListener("click", () => {
    if (!navigator.geolocation) {
        alert("Geolocation is not supported by your browser.");
        return;
    }
    const btn = document.getElementById("use-my-location");
    btn.disabled = true;
    navigator.geolocation.getCurrentPosition(
        (pos) => {
            centerLat = pos.coords.latitude;
            centerLon = pos.coords.longitude;
            // No place name: the box shows the coordinates, and a link carries
            // only lat and lon
            locationName = null;
            locationInput.value = `${centerLat.toFixed(4)}, ${centerLon.toFixed(4)}`;
            locationDropdown.classList.remove("open");
            btn.disabled = false;
            updateOptimizeBtn();
        },
        (err) => {
            alert("Could not get your location. Please search manually.");
            btn.disabled = false;
        },
        { timeout: 10000 }
    );
});

// Scroll wheel adjusts number inputs
function addScrollWheel(id, min, max) {
    document.getElementById(id).addEventListener("wheel", (e) => {
        e.preventDefault();
        const input = e.currentTarget;
        const step = e.shiftKey ? 10 : 1;
        const delta = e.deltaY < 0 ? step : -step;
        const current = parseInt(input.value) || 0;
        input.value = Math.max(min, Math.min(max, current + delta));
        input.dispatchEvent(new Event("input", { bubbles: true }));
    });
}
addScrollWheel("max-driving-minutes", 1, 480);
document.getElementById("max-driving-minutes").addEventListener("input", updateOptimizeBtn);
addScrollWheel("route-extra-minutes", 1, 720);
document.getElementById("route-extra-minutes").addEventListener("input", updateOptimizeBtn);

// Driving time: from a location, or along a route
function setDrivingKind(kind) {
    drivingKind = kind;
    document.querySelectorAll(".driving-kind-btn").forEach(b => {
        b.classList.toggle("active", b.dataset.kind === kind);
    });
    document.getElementById("radius-inputs").style.display = kind === "location" ? "" : "none";
    document.getElementById("route-inputs").style.display = kind === "route" ? "" : "none";
    updateOptimizeBtn();
}
document.querySelectorAll(".driving-kind-btn").forEach(btn => {
    btn.addEventListener("click", () => setDrivingKind(btn.dataset.kind));
});

// Destination search, like the location search above
const destinationInput = document.getElementById("destination-input");
const destinationDropdown = document.getElementById("destination-dropdown");
let destinationTimeout = null;
let activeDestinationIndex = -1;

function selectDestination(result) {
    destLat = parseFloat(result.lat);
    destLon = parseFloat(result.lon);
    destName = result.display_name;
    destinationInput.value = result.display_name;
    destinationDropdown.classList.remove("open");
    updateOptimizeBtn();
}

destinationInput.addEventListener("input", () => {
    const q = destinationInput.value.trim();
    if (q.length < 3) {
        destinationDropdown.classList.remove("open");
        return;
    }
    clearTimeout(destinationTimeout);
    destinationTimeout = setTimeout(async () => {
        try {
            const resp = await fetch(
                `https://nominatim.openstreetmap.org/search?q=${encodeURIComponent(q)}&format=json&limit=5`,
                { headers: { "Accept-Language": "en" } }
            );
            const results = await resp.json();
            destinationDropdown.innerHTML = "";
            activeDestinationIndex = -1;
            results.forEach(r => {
                const item = document.createElement("div");
                item.className = "location-dropdown-item";
                item.textContent = r.display_name;
                item.addEventListener("mousedown", (e) => {
                    e.preventDefault();
                    selectDestination(r);
                });
                destinationDropdown.appendChild(item);
            });
            destinationDropdown.classList.toggle("open", results.length > 0);
        } catch {
            destinationDropdown.classList.remove("open");
        }
    }, 300);
});
destinationInput.addEventListener("keydown", (e) => {
    const items = destinationDropdown.querySelectorAll(".location-dropdown-item");
    if (!items.length) return;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        activeDestinationIndex = e.key === "ArrowDown"
            ? Math.min(activeDestinationIndex + 1, items.length - 1)
            : Math.max(activeDestinationIndex - 1, 0);
        items.forEach((el, i) => el.classList.toggle("active", i === activeDestinationIndex));
    } else if (e.key === "Enter" && activeDestinationIndex >= 0) {
        e.preventDefault();
        items[activeDestinationIndex].dispatchEvent(new MouseEvent("mousedown"));
    }
});
destinationInput.addEventListener("blur", () => {
    setTimeout(() => destinationDropdown.classList.remove("open"), 150);
});

locationInput.addEventListener("blur", () => {
    locationDropdown.scrollTop = 0;
    locationDropdown.classList.remove("open");
});

locationInput.addEventListener("focus", () => {
    if (locationDropdown.children.length > 0) {
        locationDropdown.classList.add("open");
    }
});

// Clear stale file input on page load
document.getElementById("csv-input").value = "";

// Parse CSV client-side
document.getElementById("csv-input").addEventListener("change", e => {
    const file = e.target.files[0];
    if (!file) return;

    const status = document.getElementById("file-status");
    status.textContent = "Processing eBird data...";
    status.className = "form-hint";

    const reader = new FileReader();
    reader.onload = ev => {
        // Parse in chunks so the browser can paint progress updates between batches
        requestAnimationFrame(() => requestAnimationFrame(() => {
            try {
                const text = ev.target.result;
                const lines = text.split("\n");
                if (lines.length < 2) {
                    status.textContent = "No observations found. Is this a valid eBird CSV?";
                    status.className = "form-hint error";
                    return;
                }

                const header = parseCSVLine(lines[0]);
                const nameIdx = header.indexOf("Common Name");
                const sciIdx = header.indexOf("Scientific Name");
                const countIdx = header.indexOf("Count");
                const stateIdx = header.indexOf("State/Province");
                const countyIdx = header.indexOf("County");
                const dateIdx = header.indexOf("Date");
                if (nameIdx === -1) {
                    status.textContent = "No observations found. Is this a valid eBird CSV?";
                    status.className = "form-hint error";
                    return;
                }

                const observations = [];
                const CHUNK = 5000;
                let i = 1;

                function processChunk() {
                    const end = Math.min(i + CHUNK, lines.length);
                    for (; i < end; i++) {
                        if (!lines[i].trim()) continue;
                        const cols = parseCSVLine(lines[i]);
                        let name = cols[nameIdx] || "";
                        const sci = cols[sciIdx] || "";
                        const count = cols[countIdx] || "";
                        if (count === "0") continue;
                        const parenIdx = name.indexOf(" (");
                        if (parenIdx !== -1) name = name.substring(0, parenIdx);
                        if (name.includes("/") || name.includes(" sp.") || sci.includes(" x ")) continue;
                        const stateCode = cols[stateIdx] || "";
                        const countryCode = stateCode.includes("-") ? stateCode.split("-")[0] : "";
                        if (name) {
                            observations.push({ name, sci, countryCode, state: stateCode, county: cols[countyIdx] || "", date: cols[dateIdx] || "" });
                        }
                    }
                    if (i < lines.length) {
                        status.textContent = `Processing eBird data... ${Math.round((i / lines.length) * 100)}%`;
                        setTimeout(processChunk, 0);
                    } else {
                        allObservations = observations;
                        if (allObservations.length === 0) {
                            status.textContent = "No observations found. Is this a valid eBird CSV?";
                            status.className = "form-hint error";
                            return;
                        }
                        populateScopeDropdowns();
                        scopeRegionIndex = buildScopeRegionIndex();
                        updateLifeList();
                        updateOptimizeBtn();
                    }
                }
                processChunk();
            } catch (err) {
                status.textContent = "Failed to parse CSV file.";
                status.className = "form-hint error";
            }
        }));
    };
    reader.onerror = () => {
        status.textContent = "Failed to read file.";
        status.className = "form-hint error";
    };
    reader.readAsText(file);
});

function parseObservations(csvText) {
    const lines = csvText.split("\n");
    if (lines.length < 2) return [];

    const header = parseCSVLine(lines[0]);
    const nameIdx = header.indexOf("Common Name");
    const sciIdx = header.indexOf("Scientific Name");
    const countIdx = header.indexOf("Count");
    const stateIdx = header.indexOf("State/Province");
    const countyIdx = header.indexOf("County");
    const dateIdx = header.indexOf("Date");
    if (nameIdx === -1) return [];

    const observations = [];
    for (let i = 1; i < lines.length; i++) {
        if (!lines[i].trim()) continue;
        const cols = parseCSVLine(lines[i]);
        let name = cols[nameIdx] || "";
        const sci = cols[sciIdx] || "";
        const count = cols[countIdx] || "";

        // Skip zero-count entries (species reported as absent)
        if (count === "0") continue;

        // Strip subspecies parenthetical
        const parenIdx = name.indexOf(" (");
        if (parenIdx !== -1) name = name.substring(0, parenIdx);

        // Skip hybrids and sp. groups
        if (name.includes("/") || name.includes(" sp.") || sci.includes(" x ")) continue;

        const stateCode = cols[stateIdx] || "";
        const countryCode = stateCode.includes("-") ? stateCode.split("-")[0] : "";

        if (name) {
            observations.push({
                name,
                sci,
                countryCode,
                state: stateCode,
                county: cols[countyIdx] || "",
                date: cols[dateIdx] || "",
            });
        }
    }
    return observations;
}

function formatDriveMinutes(m) {
    const h = Math.floor(m / 60), min = m % 60;
    return h > 0 ? `${h}h ${String(min).padStart(2, "0")}m` : `${min} min`;
}

// One-line summary of how a driving-time result is reached, e.g.
// "45 min drive", "1h 20m drive · 6 km from nearest road",
// "1h 05m drive + ferry · 2 km from ferry landing". Empty for other searches.
function driveSummary(h) {
    if (h.drive_minutes == null) return "";
    let text = `${formatDriveMinutes(h.drive_minutes)} drive`;
    if (h.by_ferry) text += " + ferry";
    if (h.off_road_km != null) {
        text += ` · ${h.off_road_km} km from ${h.from_landing ? "ferry landing" : "nearest road"}`;
    }
    return `<span class="drive-info">${text}</span>`;
}

function regionName(code) {
    return regionNames[code] || code;
}

function inMajorRegion(region, countryCode, state) {
    return region.members.includes(countryCode) || region.members.includes(state);
}

// The major regions the uploaded list has sightings in
function observedMajorRegions() {
    const states = new Set(allObservations.map(o => o.state).filter(Boolean));
    return majorRegions.filter(r => [...states].some(s => inMajorRegion(r, s.split("-")[0], s)));
}

function populateScopeDropdowns() {
    const country = document.getElementById("scope-country").value;
    const state = document.getElementById("scope-state").value;

    // Countries: always all
    const countrySel = document.getElementById("scope-country");
    const countries = new Set();
    for (const obs of allObservations) {
        if (obs.countryCode) countries.add(obs.countryCode);
    }
    countrySel.innerHTML = '<option value="">World (all countries)</option>';
    const majorCodes = observedMajorRegions().map(r => r.code);
    const addOptions = (codes, label) => {
        const group = document.createElement("optgroup");
        group.label = label;
        for (const code of codes) {
            const opt = document.createElement("option");
            opt.value = code;
            opt.textContent = regionName(code);
            group.appendChild(opt);
        }
        if (codes.length > 0) countrySel.appendChild(group);
    };
    addOptions(majorCodes, "Major regions");
    addOptions([...countries].sort((a, b) => regionName(a).localeCompare(regionName(b))), "Countries");
    countrySel.value = countries.has(country) || majorCodes.includes(country) ? country : "";
    countrySel.disabled = false;

    // States: filtered by country, hidden until a country is selected
    const stateSel = document.getElementById("scope-state");
    const states = new Set();
    if (countrySel.value) {
        for (const obs of allObservations) {
            if (obs.state && obs.countryCode === countrySel.value) {
                states.add(obs.state);
            }
        }
    }
    if (!countrySel.value || states.size === 0) {
        stateSel.style.display = "none";
        stateSel.innerHTML = '<option value="">All states/provinces</option>';
        stateSel.value = "";
    } else {
        stateSel.style.display = "";
        stateSel.innerHTML = '<option value="">All states/provinces</option>';
        for (const code of [...states].sort((a, b) => regionName(a).localeCompare(regionName(b)))) {
            const opt = document.createElement("option");
            opt.value = code;
            opt.textContent = regionName(code);
            stateSel.appendChild(opt);
        }
        stateSel.value = states.has(state) ? state : "";
        stateSel.disabled = false;
    }

    // Counties: filtered by country and state, hidden until a state is selected
    const countySel = document.getElementById("scope-county");
    const county = countySel.value;
    const activeState = stateSel.value;
    const counties = new Set();
    if (activeState) {
        for (const obs of allObservations) {
            if (obs.county
                && (!countrySel.value || obs.countryCode === countrySel.value)
                && obs.state === activeState) {
                counties.add(obs.county);
            }
        }
    }
    if (!activeState || counties.size === 0) {
        countySel.style.display = "none";
        countySel.innerHTML = '<option value="">All counties</option>';
        countySel.value = "";
    } else {
        countySel.style.display = "";
        countySel.innerHTML = '<option value="">All counties</option>';
        for (const c of [...counties].sort()) {
            const opt = document.createElement("option");
            opt.value = c;
            opt.textContent = c;
            countySel.appendChild(opt);
        }
        countySel.value = counties.has(county) ? county : "";
        countySel.disabled = false;
    }
}

document.getElementById("scope-country").addEventListener("change", () => {
    populateScopeDropdowns();
    updateLifeList();
});

document.getElementById("scope-state").addEventListener("change", () => {
    const state = document.getElementById("scope-state").value;
    if (state && !document.getElementById("scope-country").value) {
        const obs = allObservations.find(o => o.state === state);
        if (obs) document.getElementById("scope-country").value = obs.countryCode;
    }
    populateScopeDropdowns();
    updateLifeList();
});

document.getElementById("scope-county").addEventListener("change", () => {
    const county = document.getElementById("scope-county").value;
    if (county) {
        const obs = allObservations.find(o => o.county === county);
        if (obs) {
            if (!document.getElementById("scope-country").value) {
                document.getElementById("scope-country").value = obs.countryCode;
            }
            if (!document.getElementById("scope-state").value) {
                document.getElementById("scope-state").value = obs.state;
            }
        }
    }
    populateScopeDropdowns();
    updateLifeList();
});

function updateLifeList() {
    const country = document.getElementById("scope-country").value;
    const state = document.getElementById("scope-state").value;
    const county = document.getElementById("scope-county").value;

    let filtered = allObservations;
    const major = majorRegions.find(r => r.code === country);
    if (major) filtered = filtered.filter(o => inMajorRegion(major, o.countryCode, o.state));
    else if (country) filtered = filtered.filter(o => o.countryCode === country);
    if (state) filtered = filtered.filter(o => o.state === state);
    if (county) filtered = filtered.filter(o => o.county === county);

    if (listType === "year") {
        const currentYear = String(new Date().getFullYear());
        filtered = filtered.filter(o => o.date.startsWith(currentYear));
    }

    const seen = new Set();
    for (const obs of filtered) seen.add(obs.name);
    lifeList = Array.from(seen);

    // Build scope label
    let label = "World";
    if (county) label = county;
    else if (state) label = regionName(state);
    else if (country) label = regionName(country);

    const listLabel = listType === "year" ? "year list" : "life list";

    const status = document.getElementById("file-status");
    status.textContent = `${lifeList.length} species on your ${label} ${listLabel}`;
    status.className = "form-hint loaded";
}

// "lifers" only fits a whole life list: not a year list, and not one region's.
// Set when a search runs and kept with its results, so changing the sidebar
// doesn't relabel them.
function targetNoun() {
    const wholeLifeList = targetMode === "lifelist" && lifelistSource === "upload"
        && listType === "life" && !document.getElementById("scope-country").value;
    return wholeLifeList ? "lifers" : "targets";
}

function parseCSVLine(line) {
    const result = [];
    let current = "";
    let inQuotes = false;
    for (let i = 0; i < line.length; i++) {
        const ch = line[i];
        if (inQuotes) {
            if (ch === '"' && line[i + 1] === '"') {
                current += '"';
                i++;
            } else if (ch === '"') {
                inQuotes = false;
            } else {
                current += ch;
            }
        } else {
            if (ch === '"') {
                inQuotes = true;
            } else if (ch === ",") {
                result.push(current.trim());
                current = "";
            } else {
                current += ch;
            }
        }
    }
    result.push(current.trim());
    return result;
}

// Run optimization
let lastRequestBody = null;
let excludedLocalityIds = [];
let newlyLoadedIds = new Set(); // hotspots added by the latest "load more"

document.getElementById("optimize-btn").addEventListener("click", async () => {
    excludedLocalityIds = [];
    await runOptimization();
});

async function runOptimization(k = getResultsCount()) {
    if (searchMode === "driving" && drivingKind === "route") {
        routeExcluded = [];
        return runRoutePlan();
    }
    const btnLabel = activeTripId ? "Re-optimize Trip" : "Find Hotspots";
    resultsMode = "explore";
    const btn = document.getElementById("optimize-btn");
    btn.disabled = true;
    btn.textContent = "Optimizing...";

    if (targetMode === "search" && selectedSpeciesList.length === 0) {
        alert("Please select at least one species first.");
        btn.disabled = false;
        btn.textContent = btnLabel;
        return;
    }

    const body = {
        start_date: getDateValue("start"),
        end_date: getDateValue("end"),
        k,
        confidence: getConfidence(),
        ...getDataSettings(),
        include_recent: false,
    };
    // A trip's life list is fixed, but its scope isn't restored to the sidebar
    const noun = activeTripId ? lastResultsData?.noun || "targets" : targetNoun();

    if (targetMode === "search") {
        body.target_species = selectedSpeciesList.map(sp => sp.comName).filter(s => !seenSpecies.has(s));
    } else if (lifelistSource === "fresh") {
        body.life_list = [...seenSpecies];
    } else {
        body.life_list = [...new Set([...lifeList, ...seenSpecies])];
    }

    if (searchMode === "driving") {
        if (centerLat == null || centerLon == null) {
            alert("Please select a location first.");
            btn.disabled = false;
            btn.textContent = btnLabel;
            return;
        }
        const maxMin = parseInt(document.getElementById("max-driving-minutes").value);
        if (!maxMin || maxMin < 1) {
            alert("Please enter a valid driving time.");
            btn.disabled = false;
            btn.textContent = btnLabel;
            return;
        }
        body.center_lat = centerLat;
        body.center_lon = centerLon;
        body.max_driving_minutes = maxMin;
    } else {
        const counties = Array.from(selectedCounties);
        const states = Array.from(selectedStates);
        const countries = Array.from(selectedCountries);
        if (counties.length > 0) {
            // Send state|county pairs for unambiguous filtering
            body.state_counties = counties.map(v => {
                const [state, county] = v.split("|");
                return { state, county };
            });
        } else if (states.length > 0) {
            body.states = states;
            body.countries = countries; // some countries share state names
        } else if (countries.length > 0) {
            body.countries = countries;
        } else if (selectedMajorRegion) {
            body.major_region = selectedMajorRegion;
        }
    }

    if (excludedLocalityIds.length > 0) {
        body.exclude_locality_ids = excludedLocalityIds;
    }

    lastRequestBody = body;
    const searchQuery = buildSearchQuery({
        targetMode, lifelistSource, listType, searchMode, locationName, body,
        speciesCodes: selectedSpeciesList.map(sp => sp.speciesCode),
    });

    try {
        const resp = await fetch("/api/optimize", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
        });
        if (!resp.ok) {
            let msg = "Optimization failed";
            try {
                const err = await resp.json();
                msg = err.detail || msg;
            } catch {
                if (resp.status === 502 || resp.status === 504) {
                    msg = "The search timed out. Try a smaller area or date range.";
                } else {
                    msg = `Server error (${resp.status}). Please try again.`;
                }
            }
            throw new Error(msg);
        }
        const data = await resp.json();
        data.noun = noun;
        data.next_offset = k;
        setPageQuery(searchQuery);
        newlyLoadedIds.clear();
        startRecentSightings(data.hotspots);
        renderResults(data);
        markTripDirty();
    } catch (err) {
        const msg = err instanceof TypeError
            ? "Connection lost. Please check your internet and try again."
            : err.message;
        setMapFullscreen(false);
        document.getElementById("results").innerHTML =
            `<div class="empty-state"><p>${msg}</p></div>`;
    } finally {
        btn.disabled = false;
        btn.textContent = btnLabel;
    }
}

// How many hotspots have been requested so far. Trips saved before "load more"
// existed asked for all of theirs in one search.
function nextResultsOffset(data) {
    return data.next_offset ?? lastRequestBody?.k ?? data.hotspots.length;
}

async function loadMoreResults() {
    const btn = document.getElementById("load-more-btn");
    btn.disabled = true;
    btn.textContent = "Loading...";

    const results = lastResultsData;
    const offset = nextResultsOffset(results);
    const k = getResultsCount();
    let more;
    try {
        // Repeat the original search, not whatever the sidebar says now
        const resp = await fetch("/api/optimize", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ ...lastRequestBody, k, offset, include_recent: false }),
        });
        if (!resp.ok) throw new Error(`Server error (${resp.status})`);
        more = await resp.json();
    } catch (err) {
        console.error("Error loading more hotspots:", err);
        btn.disabled = false;
        btn.textContent = "Couldn't load more. Try again";
        return;
    }
    // A new search or another trip replaced these results while waiting
    if (lastResultsData !== results) return;

    const loadedIds = new Set(results.hotspots.map(h => h.locality_id));
    const added = more.hotspots.filter(h => !loadedIds.has(h.locality_id));
    newlyLoadedIds = new Set(added.map(h => h.locality_id));
    startRecentSightings(added);
    results.hotspots.push(...added);
    results.next_offset = offset + k;
    results.has_more = more.has_more;
    results.total_expected_lifers = more.total_expected_lifers;
    results.species_combined_probs = more.species_combined_probs;
    markTripDirty();

    // The user may have switched to Plan, or a new search may have failed
    if (!document.getElementById("results-view-container")) return;
    updateMap(true);
    if (resultsMode !== "explore") return;
    const openIds = [...document.querySelectorAll(".hotspot-card:has(.hotspot-body.open)")]
        .map(card => card.dataset.localityId);
    renderResultsView();
    openIds.forEach(id => toggleHotspotBody(id));
}

// --- Birding along a route --------------------------------------------------
// Hotspots the user excluded from the route. The recommendations are refitted
// without them. Stays are always the optimizer's suggestion (Nick, Dec 31: not
// adjustable).
let routeExcluded = [];
// A plan with a ferry anywhere gets this line. One place to change or remove it.
const FERRY_NOTE = "This trip crosses a ferry. Check the ferry schedule before you go.";

async function runRoutePlan() {
    const btnLabel = activeTripId ? "Re-optimize Trip" : "Find Hotspots";
    resultsMode = "explore";
    const btn = document.getElementById("optimize-btn");
    btn.disabled = true;
    btn.textContent = "Planning...";
    const noun = activeTripId ? lastResultsData?.noun || "targets" : targetNoun();

    const body = {
        start_date: getDateValue("start"),
        end_date: getDateValue("end"),
        origin_lat: centerLat,
        origin_lon: centerLon,
        destination_lat: destLat,
        destination_lon: destLon,
        extra_minutes: parseInt(document.getElementById("route-extra-minutes").value),
        exclude_locality_ids: routeExcluded,
        confidence: getConfidence(),
        ...getDataSettings(),
        include_recent: false,
    };
    if (targetMode === "search") {
        body.target_species = selectedSpeciesList.map(sp => sp.comName).filter(s => !seenSpecies.has(s));
    } else if (lifelistSource === "fresh") {
        body.life_list = [...seenSpecies];
    } else {
        body.life_list = [...new Set([...lifeList, ...seenSpecies])];
    }
    lastRequestBody = body;
    const searchQuery = buildSearchQuery({
        targetMode, lifelistSource, listType, searchMode, locationName, destName, body,
        speciesCodes: selectedSpeciesList.map(sp => sp.speciesCode),
    });

    try {
        const resp = await fetch("/api/route-plan", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
        });
        if (!resp.ok) {
            let msg = `Server error (${resp.status}). Please try again.`;
            try { msg = (await resp.json()).detail || msg; } catch { /* keep the status */ }
            throw new Error(msg);
        }
        const route = await resp.json();
        route.origin = { lat: centerLat, lon: centerLon, name: locationName };
        route.destination = { lat: destLat, lon: destLon, name: destName };
        const asHotspot = (h) => ({ ...h, drive_minutes: h.minutes_from_start });
        const data = {
            route,
            noun,
            hotspots: [...route.stops, ...route.alternatives].map(asHotspot),
            total_expected_lifers: route.total_expected_lifers,
            num_candidate_hotspots: route.num_candidate_hotspots,
            num_potential_lifers: route.num_potential_lifers,
            species_combined_probs: route.species_combined_probs,
            has_more: false,
        };
        setPageQuery(searchQuery);
        newlyLoadedIds.clear();
        // The other stops' sightings load when their cards are opened
        data.hotspots.forEach(h => { h.recently_birded = null; });
        startRecentSightings(data.hotspots.slice(0, route.stops.length));
        renderResults(data);
        markTripDirty();
    } catch (err) {
        const msg = err instanceof TypeError
            ? "Connection lost. Please check your internet and try again."
            : err.message;
        setMapFullscreen(false);
        document.getElementById("results").innerHTML =
            `<div class="empty-state"><p>${msg}</p></div>`;
    } finally {
        btn.disabled = false;
        btn.textContent = btnLabel;
        updateOptimizeBtn();
    }
}

// Re-plan after excluding a hotspot, from the original search's settings.
function replanRoute() {
    const body = lastRequestBody;
    centerLat = body.origin_lat;
    centerLon = body.origin_lon;
    destLat = body.destination_lat;
    destLon = body.destination_lon;
    document.getElementById("route-extra-minutes").value = body.extra_minutes;
    runRoutePlan();
}

function escapeText(text) {
    const el = document.createElement("span");
    el.textContent = text;
    return el.innerHTML;
}

function routeStopMeta(h) {
    const parts = [h.detour_minutes > 0 ? `+${h.detour_minutes} min drive` : "On the way"];
    if (h.by_ferry) parts.push("crosses a ferry");
    if (h.off_road_km != null) {
        parts.push(`${h.off_road_km} km from ${h.from_landing ? "ferry landing" : "nearest road"}`);
    }
    return `<span class="drive-info">${parts.join(" · ")}</span>`;
}

function renderRouteView() {
    const data = lastResultsData;
    const route = data.route;
    const container = document.getElementById("results-view-container");
    const noun = data.noun || "targets";
    const byId = Object.fromEntries(data.hotspots.map(h => [h.locality_id, h]));
    const stops = route.stops.map(s => byId[s.locality_id]);
    const alternatives = route.alternatives.map(s => byId[s.locality_id]);

    let html = "";
    if (route.ferry_on_route) html += `<div class="route-note">${FERRY_NOTE}</div>`;
    html += `
        <div class="section-title-row">
            <div class="section-title">Recommended Hotspots${copyLinkButton()}</div>
            <div class="expand-collapse-btns">
                <button class="expand-collapse-btn" id="expand-all-btn">Expand All</button>
                <button class="expand-collapse-btn" id="collapse-all-btn">Collapse All</button>
            </div>
        </div>
    `;
    if (stops.length === 0) {
        html += `<div class="empty-state"><p>No stops fit in ${route.extra_minutes} extra minutes. Try more time.</p></div>`;
    }
    // Numbered in one run, the recommended stops first, as on the map
    const card = (h, i, isStop) => {
        const inItinerary = itinerary.some(it => it.locality_id === h.locality_id);
        return `
            <div class="hotspot-card ${isStop ? "route-stop" : "route-alt"}" data-locality-id="${h.locality_id}">
                <div class="hotspot-header">
                    <span class="rank">${i + 1}</span>
                    <span class="name">${h.locality}${unofficialTag(h)}${routeStopMeta(h)}</span>
                    <span class="gain-group">
                        <span class="gain">+${h.added_expected.toFixed(2)} ${noun}</span>
                        ${isStop || h.fits ? "" : `<span class="gain-note">More than the time left</span>`}
                    </span>
                    <button class="${inItinerary ? "added-itinerary-btn" : "add-itinerary-btn"}" data-locality-id="${h.locality_id}" title="${inItinerary ? "Remove from itinerary" : "Add to itinerary"}">
                        ${inItinerary ? "&#10003;" : "+"}
                    </button>
                </div>
                <div class="hotspot-body">
                    <div class="hotspot-meta">${h.county || regionName(h.state) || ""} &middot; ${hotspotLinks(h)} &middot;
                        <a href="#" class="exclude-btn" data-locality-id="${h.locality_id}">Exclude &amp; Recalculate</a></div>
                    <div class="route-stay">Recommended birding time: ${h.stay_minutes} min</div>
                    ${speciesTable(h)}
                </div>
            </div>
        `;
    };
    html += stops.map((h, i) => card(h, i, true)).join("");
    if (alternatives.length > 0) {
        html += `<div class="section-title" style="margin-top: 1.5rem;">Other Stops You Could Add</div>`;
        html += alternatives.map((h, i) => card(h, stops.length + i, false)).join("");
    }
    container.innerHTML = html;
    wireSeeAllButtons(container, data.hotspots);

    container.querySelectorAll(".hotspot-card[data-locality-id]").forEach(card => {
        const locId = card.dataset.localityId;
        card.querySelector(".hotspot-header").addEventListener("click", (e) => {
            if (e.target.closest("button")) return;
            toggleHotspotBody(locId);
        });
        card.addEventListener("mouseenter", () => highlightHotspot(locId, true));
        card.addEventListener("mouseleave", () => highlightHotspot(locId, false));
    });
    container.querySelectorAll(".add-itinerary-btn, .added-itinerary-btn").forEach(btn => {
        btn.addEventListener("click", (e) => {
            e.stopPropagation();
            const id = parseInt(btn.dataset.localityId);
            const stopIndex = itinerary.findIndex(it => it.locality_id === id);
            if (stopIndex === -1) {
                itinerary.push(byId[id]);
                loadRecentSightings([byId[id]]);
            } else {
                itinerary.splice(stopIndex, 1);
            }
            markItineraryDirty();
            const openIds = [...container.querySelectorAll(".hotspot-card:has(.hotspot-body.open)")]
                .map(c => c.dataset.localityId);
            renderResultsView();
            openIds.forEach(openId => toggleHotspotBody(openId));
            updateMap();
        });
    });
    container.querySelectorAll(".exclude-btn").forEach(btn => {
        btn.addEventListener("click", (e) => {
            e.preventDefault();
            e.stopPropagation();
            routeExcluded.push(parseInt(btn.dataset.localityId));
            replanRoute();
        });
    });
    document.getElementById("expand-all-btn").addEventListener("click", () => {
        container.querySelectorAll(".hotspot-body").forEach(b => b.classList.add("open"));
        data.hotspots.forEach(h => loadOpenedSightings(h.locality_id));
    });
    document.getElementById("collapse-all-btn").addEventListener("click", () => {
        container.querySelectorAll(".hotspot-body").forEach(b => b.classList.remove("open"));
    });

    updateDrivingTime();
}

function renderResults(data) {
    setMapFullscreen(false);
    const el = document.getElementById("results");
    lastResultsData = data;

    const noun = data.noun || "targets";

    if (!data.hotspots || data.hotspots.length === 0) {
        el.innerHTML = `<div class="empty-state"><p>No potential ${noun} found for this area and date range.</p></div>`;
        return;
    }

    let html = `
        <div class="results-layout">
        <div class="results-list">
        <div class="results-mode-toggle">
            <button class="results-mode-btn${resultsMode === "explore" ? " active" : ""}" data-mode="explore">Explore</button>
            <button class="results-mode-btn${resultsMode === "plan" ? " active" : ""}" data-mode="plan">Plan</button>
        </div>
        <div id="metrics-container"></div>
        <div id="results-view-container"></div>
        </div>
        <div class="results-map">
            <div id="map"></div>
            <button type="button" id="map-fullscreen-btn" aria-label="Full-screen map">${FULLSCREEN_ICON}</button>
        </div>
        </div>
    `;

    el.innerHTML = html;

    document.getElementById("map-fullscreen-btn").addEventListener("click", () => {
        setMapFullscreen(!document.querySelector(".results-map").classList.contains("fullscreen"));
    });

    // Wire up mode toggle
    document.querySelectorAll(".results-mode-btn").forEach(btn => {
        btn.addEventListener("click", () => {
            document.querySelectorAll(".results-mode-btn").forEach(b => b.classList.remove("active"));
            btn.classList.add("active");
            resultsMode = btn.dataset.mode;
            renderResultsView();
        });
    });

    // Initialize map
    if (map) { map.remove(); map = null; }
    // The line went with the old map; ignore one still loading and draw it anew
    routeLine = null;
    lastRouteKey = null;
    routeRequestId++;

    map = L.map("map", { zoomControl: false });
    const theme = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
    const tiles = tileSets[theme];
    tileLayer = L.tileLayer(tiles.url, { attribution: tiles.attribution }).addTo(map);

    updateMap(true);
    renderResultsView();
}

// Full-screen map, offered on phones. Done with CSS because iPhones don't
// support the Fullscreen API for page elements.
const FULLSCREEN_ICON = `<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><line x1="2" y1="14" x2="14" y2="2"/><polyline points="8.5,2 14,2 14,7.5"/><polyline points="7.5,14 2,14 2,8.5"/></svg>`;
// Two arrows pointing in toward each other: the full-screen icon reversed.
const EXIT_FULLSCREEN_ICON = `<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><line x1="14" y1="2" x2="9" y2="7"/><polyline points="9,2.5 9,7 13.5,7"/><line x1="2" y1="14" x2="7" y2="9"/><polyline points="7,13.5 7,9 2.5,9"/></svg>`;

function setMapFullscreen(on) {
    const mapEl = document.querySelector(".results-map");
    if (!mapEl || mapEl.classList.contains("fullscreen") === on) return;
    mapEl.classList.toggle("fullscreen", on);
    if (on) lockPageScroll();
    else unlockPageScroll();
    const btn = document.getElementById("map-fullscreen-btn");
    btn.innerHTML = on ? EXIT_FULLSCREEN_ICON : FULLSCREEN_ICON;
    btn.setAttribute("aria-label", on ? "Exit full-screen map" : "Full-screen map");
    if (map) map.invalidateSize({ animate: false });
}
window.matchMedia("(max-width: 768px)").addEventListener("change", () => setMapFullscreen(false));
document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") setMapFullscreen(false);
});

// Adjust longitudes so markers cluster across the antimeridian.
// Mutates entries in place. Sets mapLngBase and mapLngOffset for reuse.
let mapLngBase = 0, mapLngOffset = 0;
function clusterLongitudes(entries) {
    mapLngBase = 0; mapLngOffset = 0;
    if (entries.length <= 1) return;
    const norm = lng => ((lng % 360) + 360) % 360;
    const sorted = entries.map(e => norm(e.lng)).sort((a, b) => a - b);
    let maxGap = 0, base = 0;
    for (let i = 1; i < sorted.length; i++) {
        const gap = sorted[i] - sorted[i - 1];
        if (gap > maxGap) { maxGap = gap; base = sorted[i]; }
    }
    const wrapGap = 360 - sorted[sorted.length - 1] + sorted[0];
    if (wrapGap > maxGap) base = sorted[0];
    mapLngBase = base;
    entries.forEach(e => {
        let lng = norm(e.lng);
        if (lng < base) lng += 360;
        e.lng = lng;
    });
    const avg = entries.reduce((s, e) => s + e.lng, 0) / entries.length;
    mapLngOffset = Math.round(avg / 360) * 360;
    if (mapLngOffset !== 0) entries.forEach(e => { e.lng -= mapLngOffset; });
}

// Apply the same clustering adjustment to any raw longitude
function adjustLng(lng) {
    const norm = ((lng % 360) + 360) % 360;
    let adjusted = norm;
    if (adjusted < mapLngBase) adjusted += 360;
    return adjusted - mapLngOffset;
}

// Itinerary stops are lettered: A-Z, then AA, AB, ...
function stopLetter(index) {
    let letters = "";
    for (let n = index + 1; n > 0; n = Math.floor((n - 1) / 26)) {
        letters = String.fromCharCode(65 + (n - 1) % 26) + letters;
    }
    return letters;
}

// A car and a flag, for the ends of a route
const START_ICON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M18.92 6.01C18.72 5.42 18.16 5 17.5 5h-11c-.66 0-1.21.42-1.42 1.01L3 12v8c0 .55.45 1 1 1h1c.55 0 1-.45 1-1v-1h12v1c0 .55.45 1 1 1h1c.55 0 1-.45 1-1v-8l-2.08-5.99zM6.5 16c-.83 0-1.5-.67-1.5-1.5S5.67 13 6.5 13s1.5.67 1.5 1.5S7.33 16 6.5 16zm11 0c-.83 0-1.5-.67-1.5-1.5s.67-1.5 1.5-1.5 1.5.67 1.5 1.5-.67 1.5-1.5 1.5zM5 11l1.5-4.5h11L19 11H5z"/></svg>`;
const END_ICON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M14.4 6L14 4H5v17h2v-7h5.6l.4 2h7V6z"/></svg>`;

function updateMap(fitToResults = false) {
    if (!map) return;

    // Clear existing markers
    Object.values(markers).forEach(m => m.remove());
    markers = {};

    const resultIds = new Set();

    // Collect all marker data, then add in z-order (lowest priority first)
    const markerEntries = [];

    const route = lastResultsData?.route;
    if (lastResultsData) {
        // Compute adjusted ranking by marginal gain accounting for itinerary
        const itinMiss = {};
        itinerary.forEach(h => {
            h.target_species.filter(sp => !seenSpecies.has(sp.common_name)).forEach(sp => {
                itinMiss[sp.common_name] = (itinMiss[sp.common_name] ?? 1) * (1 - sp.probability);
            });
        });
        const rankedIds = [...lastResultsData.hotspots]
            .map(h => ({ locality_id: h.locality_id, gain: h.target_species.filter(sp => !seenSpecies.has(sp.common_name)).reduce((sum, sp) => sum + sp.probability * (itinMiss[sp.common_name] ?? 1), 0) }))
            .sort((a, b) => b.gain - a.gain);
        const rankMap = {};
        // A route's cards keep their order: recommended stops, then the others
        (route ? lastResultsData.hotspots : rankedIds).forEach((r, i) => { rankMap[r.locality_id] = i; });

        lastResultsData.hotspots.forEach(h => {
            resultIds.add(h.locality_id);
            const itineraryIdx = itinerary.findIndex(it => it.locality_id === h.locality_id);
            const inItinerary = itineraryIdx !== -1;
            const adjRank = rankMap[h.locality_id];
            const label = inItinerary ? stopLetter(itineraryIdx) : String(adjRank + 1);
            const markerClass = inItinerary ? "map-marker-inner itinerary-marker" : "map-marker-inner";
            const order = inItinerary ? itineraryIdx : adjRank;
            markerEntries.push({ locality_id: h.locality_id, lat: h.latitude, lng: h.longitude, label, markerClass, inItinerary, order, isResult: true });
        });
    }

    if (route) {
        // The trip's start and end: icons, since letters are the plan's stops
        [["origin", START_ICON, "Start", route.origin], ["destination", END_ICON, "End", route.destination]].forEach(([key, label, title, p]) => {
            markerEntries.push({ locality_id: key, lat: p.lat, lng: p.lon, label, title,
                markerClass: "map-marker-inner route-end-marker", inItinerary: true, order: -1, isResult: true });
        });
    }

    itinerary.forEach((it, idx) => {
        if (resultIds.has(it.locality_id)) return;
        markerEntries.push({ locality_id: it.locality_id, lat: it.latitude, lng: it.longitude, label: stopLetter(idx), markerClass: "map-marker-inner itinerary-marker", inItinerary: true, order: idx, isResult: false });
    });

    // Cluster longitudes so markers near the antimeridian group correctly
    clusterLongitudes(markerEntries);

    // Build bounds from adjusted coordinates
    const resultBounds = markerEntries.filter(e => e.isResult).map(e => [e.lat, e.lng]);
    const allBounds = markerEntries.map(e => [e.lat, e.lng]);

    // Sort: non-itinerary before itinerary, then higher order first (so lower order renders last = on top)
    markerEntries.sort((a, b) => {
        if (a.inItinerary !== b.inItinerary) return a.inItinerary ? 1 : -1;
        return b.order - a.order;
    });

    markerEntries.forEach((e, i) => {
        const icon = L.divIcon({
            className: "map-marker",
            html: `<div class="${e.markerClass}" data-locality-id="${e.locality_id}">${e.label}</div>`,
            iconSize: [28, 28],
            iconAnchor: [14, 14],
        });
        const marker = L.marker([e.lat, e.lng], { icon, zIndexOffset: i * 10, title: e.title || "", keyboard: !e.title }).addTo(map);
        markers[e.locality_id] = marker;
        if (e.title) return; // a route's start or end: no card to highlight or open

        marker.on("mouseover", () => highlightHotspot(e.locality_id, true));
        marker.on("mouseout", () => highlightHotspot(e.locality_id, false));
        marker.on("click", () => {
            setMapFullscreen(false); // the card is behind it
            toggleHotspotBody(e.locality_id, true);
        });
    });

    // Remove old fit control and add new one
    if (map._fitControl) { map.removeControl(map._fitControl); }
    const fitBounds = fitToResults && resultBounds.length > 0 ? resultBounds : allBounds;
    if (fitToResults && fitBounds.length > 0) {
        map.fitBounds(fitBounds, { padding: [30, 30] });
    }
    if (allBounds.length > 0) {
        const FitControl = L.Control.extend({
            options: { position: "topright" },
            onAdd() {
                const btn = L.DomUtil.create("button", "map-fit-btn");
                btn.title = "Zoom to fit all hotspots";
                btn.innerHTML = `<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><polyline points="1,5 1,1 5,1"/><polyline points="11,1 15,1 15,5"/><polyline points="15,11 15,15 11,15"/><polyline points="5,15 1,15 1,11"/></svg>`;
                L.DomEvent.disableClickPropagation(btn);
                btn.addEventListener("click", () => map.fitBounds(allBounds, { padding: [30, 30] }));
                return btn;
            }
        });
        map._fitControl = new FitControl();
        map.addControl(map._fitControl);
    }
}

let routeRequestId = 0;
let lastRouteKey = null;
let lastDrivingTime = "—";

function clearRoute() {
    if (routeLine) { routeLine.remove(); routeLine = null; }
}

function showDrivingTime(text) {
    lastDrivingTime = text;
    const el = document.getElementById("driving-time-value"); // only in Plan
    if (el) el.textContent = text;
}

// The drive through the plan's stops: its line on the map and, in Plan, its
// time. A route search's drive starts and ends at the trip's ends, so it's
// drawn in Explore too, before any stops are added.
async function updateDrivingTime() {
    const ends = lastResultsData?.route;
    if (!ends && !document.getElementById("driving-time-value")) return;

    const routeKey = (ends ? `${ends.origin.lat},${ends.origin.lon};` : "")
        + itinerary.map(h => h.locality_id).join(",")
        + (ends ? `;${ends.destination.lat},${ends.destination.lon}` : "");
    if (routeKey === lastRouteKey) {
        showDrivingTime(lastDrivingTime);
        return;
    }

    clearRoute();
    lastRouteKey = routeKey;
    const requestId = ++routeRequestId;
    if (!ends && itinerary.length < 2) {
        showDrivingTime("—");
        return;
    }
    showDrivingTime("...");
    const points = itinerary.map(h => `${h.longitude},${h.latitude}`);
    if (ends) {
        points.unshift(`${ends.origin.lon},${ends.origin.lat}`);
        points.push(`${ends.destination.lon},${ends.destination.lat}`);
    }
    const coords = points.join(";");
    try {
        const res = await fetch(`https://router.project-osrm.org/route/v1/driving/${coords}?overview=full&geometries=geojson`);
        const data = await res.json();
        if (requestId !== routeRequestId) return;
        if (data.code === "Ok" && data.routes.length > 0) {
            const seconds = data.routes[0].duration;
            const hours = Math.floor(seconds / 3600);
            const minutes = Math.round((seconds % 3600) / 60);
            showDrivingTime(hours > 0 ? `${hours}h ${minutes}m` : `${minutes}m`);

            if (map) {
                const geojson = data.routes[0].geometry;
                // Shift route coordinates to match clustered marker longitudes,
                // keeping consecutive points continuous to avoid wrapping artifacts.
                geojson.coordinates = geojson.coordinates.map(([lng, lat], i, arr) => {
                    let adj = adjustLng(lng);
                    if (i > 0) {
                        const prevLng = arr[i - 1][0];
                        // Keep this point within 180° of the previous (already-adjusted) point
                        while (adj - prevLng > 180) adj -= 360;
                        while (prevLng - adj > 180) adj += 360;
                    }
                    arr[i][0] = adj;   // store adjusted value for next iteration
                    return [adj, lat];
                });
                const accent = getComputedStyle(document.documentElement).getPropertyValue("--accent").trim();
                routeLine = L.geoJSON(geojson, {
                    style: { color: accent, weight: 3, opacity: 0.7 }
                }).addTo(map);
            }
        } else {
            showDrivingTime("N/A");
        }
    } catch {
        if (requestId === routeRequestId) showDrivingTime("N/A");
    }
}

function renderMetrics() {
    const data = lastResultsData;
    if (!data) return;
    const metricsEl = document.getElementById("metrics-container");
    if (!metricsEl) return;
    const isSearch = targetMode === "search";
    const noun = data.noun || "targets";

    if (resultsMode === "explore" && data.route) {
        const r = data.route;
        const over = r.extra_minutes_used > r.extra_minutes;
        metricsEl.innerHTML = `<div class="metrics">
            <div class="metric-card">
                <div class="value">${r.total_expected_lifers.toFixed(2)}</div>
                <div class="label">Expected ${noun}</div>
            </div>
            <div class="metric-card">
                <div class="value${over ? " over-budget" : ""}">${r.extra_minutes_used} min</div>
                <div class="label">Of ${r.extra_minutes} extra min (${r.drive_minutes_added} driving)</div>
            </div>
            <div class="metric-card">
                <div class="value">${r.stops.length}</div>
                <div class="label">Stops</div>
            </div>
        </div>`;
    } else if (resultsMode === "explore") {
        const avgLifers = data.hotspots.length > 0
            ? (data.hotspots.reduce((sum, h) => sum + h.target_species.reduce((s, sp) => s + sp.probability, 0), 0) / data.hotspots.length).toFixed(2)
            : "0";
        metricsEl.innerHTML = `<div class="metrics">
            <div class="metric-card">
                <div class="value">${avgLifers}</div>
                <div class="label">Avg ${noun} per hotspot</div>
            </div>
            <div class="metric-card">
                <div class="value">${data.num_candidate_hotspots}</div>
                <div class="label">Hotspots evaluated</div>
            </div>
            ${isSearch ? "" : `
            <div class="metric-card">
                <div class="value">${data.num_potential_lifers}</div>
                <div class="label">Potential ${noun}</div>
            </div>`}
        </div>`;
    } else {
        // Calculate expected lifers as sum of marginal gains in itinerary order
        const cMiss = {};
        let expectedLifers = 0;
        itinerary.forEach(h => {
            h.target_species.filter(sp => !seenSpecies.has(sp.common_name)).forEach(sp => {
                const miss = cMiss[sp.common_name] ?? 1;
                expectedLifers += sp.probability * miss;
                cMiss[sp.common_name] = miss * (1 - sp.probability);
            });
        });
        const potentialLifers = Object.values(cMiss).filter(miss => (1 - miss) >= 0.001).length;

        metricsEl.innerHTML = `<div class="metrics">
            <div class="metric-card">
                <div class="value">${expectedLifers.toFixed(2)}</div>
                <div class="label">Expected ${noun}</div>
            </div>
            <div class="metric-card">
                <div class="value" id="driving-time-value">—</div>
                <div class="label">Driving time</div>
            </div>
            ${isSearch ? "" : `
            <div class="metric-card">
                <div class="value">${potentialLifers}</div>
                <div class="label">Potential ${noun}</div>
            </div>`}
        </div>`;
        updateDrivingTime();
    }
}

function renderResultsView() {
    renderMetrics();
    if (resultsMode === "explore") {
        renderExploreView();
    } else {
        renderPlanView();
    }
}

const SPECIES_SHOWN = 25;

// Sightings from the last 30 days load after the results, since eBird can be
// slow. Maps each hotspot still loading to the objects to fill in.
const loadingRecent = new Map(); // locality_id -> hotspot objects

// recently_birded is whether anything was reported at a hotspot, or null while
// that isn't known. A trip saved before its sightings loaded gets them on reopening.
function loadRecentSightings(hotspots) {
    hotspots.filter(h => h.recently_birded === null).forEach(h => {
        const waiting = loadingRecent.get(h.locality_id);
        if (waiting) {
            waiting.push(h);
        } else {
            loadingRecent.set(h.locality_id, [h]);
            fetchRecentSightings(h.locality_id);
        }
    });
}

// For hotspots straight from the server, which come without sightings. Also
// retries any stops in the plan whose sightings couldn't be loaded.
function startRecentSightings(hotspots) {
    hotspots.forEach(h => { h.recently_birded = null; });
    loadRecentSightings([...hotspots, ...itinerary]);
}

// A route's other stops load their sightings once opened, to ask less of eBird.
function loadOpenedSightings(localityId) {
    if (!lastResultsData?.route || resultsMode !== "explore") return;
    const h = lastResultsData.hotspots.find(h => h.locality_id === Number(localityId));
    if (!h || h.recently_birded !== null || loadingRecent.has(h.locality_id)) return;
    loadRecentSightings([h]);
    showRecentSightings(h.locality_id);
}

async function fetchRecentSightings(localityId) {
    let species = null;
    try {
        const resp = await fetch(`/api/hotspots/${localityId}/recent-species`);
        if (resp.ok) species = (await resp.json()).species;
    } catch (err) {
        console.error("Error loading recent sightings:", err);
    }
    const hotspots = loadingRecent.get(localityId);
    loadingRecent.delete(localityId);
    if (species) {
        const reported = new Set(species);
        hotspots.forEach(h => {
            h.recently_birded = reported.size > 0;
            h.target_species.forEach(sp => { sp.recently_observed = reported.has(sp.common_name); });
        });
    }
    showRecentSightings(localityId);
}

// Update only this hotspot's card, so nothing the user is doing gets interrupted.
function showRecentSightings(localityId) {
    const card = document.querySelector(`#results-view-container .hotspot-card[data-locality-id="${localityId}"]`);
    const shown = resultsMode === "explore" ? lastResultsData?.hotspots : itinerary;
    const h = shown?.find(h => h.locality_id === localityId);
    if (!card || !h) return;
    const tbody = card.querySelector("tbody");
    tbody.innerHTML = speciesRows(h, h.target_species.slice(0, tbody.rows.length));
}

// Unofficial hotspots aren't on eBird, so theirs are all sightings nearby
// (NEARBY_KM in api.py).
function recentPlace(h) {
    return h.synthetic ? "within 1 km" : "here";
}

// Whether a species was reported in the last 30 days. A cross would be
// misleading when nobody has birded the hotspot, or when eBird hasn't answered.
// Trips saved before recently_birded existed don't have it.
function recentIcon(h, sp) {
    const icon = (symbol, title, cls = "") => `<span class="recent-icon ${cls}" title="${title}">${symbol}</span>`;
    if (sp.recently_observed) return icon("\u2705", `Reported ${recentPlace(h)} in the last 30 days`);
    if (h.recently_birded === false) return icon("&ndash;", `No eBird checklists ${recentPlace(h)} in the last 30 days`, "recent-none");
    if (h.recently_birded === null) {
        return loadingRecent.has(h.locality_id)
            ? icon("...", "Loading recent sightings from eBird", "recent-none")
            : icon("\u2753", "Couldn't load recent sightings from eBird");
    }
    return icon("\u274C", `Not reported ${recentPlace(h)} in the last 30 days`);
}

function speciesRows(h, species) {
    return species.map(sp => `
        <tr>
            <td>${sp.common_name}</td>
            <td style="white-space:nowrap">
                <span class="prob-bar" style="width: ${sp.probability * 100}px"></span>
                ${(sp.probability * 100).toFixed(1)}%
            </td>
            <td style="text-align:center">${recentIcon(h, sp)}</td>
        </tr>
    `).join("");
}

function speciesTable(h) {
    const total = h.target_species.length;
    const recentHeading = `Reported${h.synthetic ? " within 1&nbsp;km" : ""} in the last 30 days?`;
    return `
        <table>
            <thead><tr><th>Species</th><th>Detection Probability</th><th>${recentHeading}</th></tr></thead>
            <tbody>${speciesRows(h, h.target_species.slice(0, SPECIES_SHOWN))}</tbody>
        </table>
        ${total > SPECIES_SHOWN ? `<button type="button" class="list-more-btn see-all-btn">See all ${total}</button>` : ""}
    `;
}

function wireSeeAllButtons(container, hotspots) {
    container.querySelectorAll(".see-all-btn").forEach(btn => {
        const card = btn.closest(".hotspot-card");
        const h = hotspots.find(h => String(h.locality_id) === card.dataset.localityId);
        let showingAll = false;
        btn.addEventListener("click", () => {
            showingAll = !showingAll;
            const species = showingAll ? h.target_species : h.target_species.slice(0, SPECIES_SHOWN);
            card.querySelector("tbody").innerHTML = speciesRows(h, species);
            btn.textContent = showingAll ? `Show top ${SPECIES_SHOWN}` : `See all ${h.target_species.length}`;
            // Collapsing a long list would otherwise leave the user far below this card
            if (!showingAll) card.scrollIntoView({ block: "start" });
        });
    });
}

function unofficialTag(h) {
    return h.synthetic ? '<span class="unofficial-tag" title="Not an eBird hotspot: a spot created by clustering personal locations">Unofficial</span>' : "";
}

// Synthetic hotspots have no page on eBird, and Google Maps wouldn't know their
// names, so their map link drops a pin on the exact coordinates.
function hotspotLinks(h) {
    const link = (url, text) => `<a href="${url}" target="_blank" rel="noopener">${text}</a>`;
    if (h.synthetic) {
        return link(`https://www.google.com/maps/search/?api=1&amp;query=${h.latitude},${h.longitude}`, "View on Google Maps");
    }
    return link(`https://ebird.org/hotspot/L${h.locality_id}`, "View on eBird") + " &middot; "
        + link(`https://www.google.com/maps/search/${encodeURIComponent(h.locality)}/@${h.latitude},${h.longitude},15z`, "View on Google Maps");
}

function renderExploreView() {
    const data = lastResultsData;
    if (!data) return;
    if (data.route) return renderRouteView();
    const container = document.getElementById("results-view-container");
    const noun = data.noun || "targets";

    let html = `
        <div class="section-title-row">
            <div class="section-title">Recommended Hotspots${copyLinkButton()}</div>
            <div class="expand-collapse-btns">
                <button class="expand-collapse-btn" id="expand-all-btn">Expand All</button>
                <button class="expand-collapse-btn" id="collapse-all-btn">Collapse All</button>
            </div>
        </div>
    `;

    // Cumulative miss probabilities from itinerary
    const itinMiss = {};
    itinerary.forEach(h => {
        h.target_species.filter(sp => !seenSpecies.has(sp.common_name)).forEach(sp => {
            itinMiss[sp.common_name] = (itinMiss[sp.common_name] ?? 1) * (1 - sp.probability);
        });
    });

    // Compute marginal gains and sort by them
    const ranked = data.hotspots.map(h => ({
        ...h,
        marginalGainAdj: h.target_species.filter(sp => !seenSpecies.has(sp.common_name)).reduce((sum, sp) => {
            const miss = itinMiss[sp.common_name] ?? 1;
            return sum + sp.probability * miss;
        }, 0),
    }));
    ranked.sort((a, b) => b.marginalGainAdj - a.marginalGainAdj);

    ranked.forEach((h, i) => {
        const inItinerary = itinerary.some(it => it.locality_id === h.locality_id);
        const marginalGain = h.marginalGainAdj;

        html += `
            <div class="hotspot-card" data-locality-id="${h.locality_id}">
                <div class="hotspot-header">
                    <span class="rank">${i + 1}</span>
                    <span class="name">${h.locality}${unofficialTag(h)}${newlyLoadedIds.has(h.locality_id) ? '<span class="new-tag">New</span>' : ""}${driveSummary(h)}</span>
                    <span class="gain-group">
                        <span class="gain">+${h.target_species.reduce((sum, sp) => sum + sp.probability, 0).toFixed(2)} ${noun}</span>
                        <span class="gain-marginal">+${marginalGain.toFixed(2)} marginal</span>
                    </span>
                    <button class="${inItinerary ? "added-itinerary-btn" : "add-itinerary-btn"}" data-locality-id="${h.locality_id}" title="${inItinerary ? "Remove from itinerary" : "Add to itinerary"}">
                        ${inItinerary ? "&#10003;" : "+"}
                    </button>
                </div>
                <div class="hotspot-body">
                    <div class="hotspot-meta">
                        ${h.county || regionName(h.state) || ""} &middot;
                        ${h.latitude.toFixed(4)}, ${h.longitude.toFixed(4)} &middot;
                        ${hotspotLinks(h)} &middot;
                        <a href="#" class="exclude-btn" data-locality-id="${h.locality_id}">Exclude &amp; Recalculate</a>
                    </div>
                    ${speciesTable(h)}
                </div>
            </div>
        `;
    });

    // The walkthrough's sample results have no search behind them
    if (data.has_more !== false && lastRequestBody) {
        html += `<button type="button" class="list-more-btn" id="load-more-btn">Load more</button>`;
    }

    container.innerHTML = html;
    document.getElementById("load-more-btn")?.addEventListener("click", loadMoreResults);
    wireSeeAllButtons(container, data.hotspots);

    // Wire up hotspot card hover and click
    container.querySelectorAll(".hotspot-card[data-locality-id]").forEach(card => {
        const locId = card.dataset.localityId;
        const header = card.querySelector(".hotspot-header");

        header.addEventListener("click", (e) => {
            if (e.target.closest(".add-itinerary-btn") || e.target.closest(".added-itinerary-btn")) return;
            toggleHotspotBody(locId);
        });
        card.addEventListener("mouseenter", () => highlightHotspot(locId, true));
        card.addEventListener("mouseleave", () => highlightHotspot(locId, false));
    });

    // Wire up buttons that add to the itinerary, or remove if already added
    container.querySelectorAll(".add-itinerary-btn, .added-itinerary-btn").forEach(btn => {
        btn.addEventListener("click", (e) => {
            e.stopPropagation();
            const localityId = parseInt(btn.dataset.localityId);
            const hotspot = data.hotspots.find(h => h.locality_id === localityId);
            if (hotspot) {
                // FLIP: capture old positions
                const oldPositions = {};
                container.querySelectorAll(".hotspot-card[data-locality-id]").forEach(card => {
                    oldPositions[card.dataset.localityId] = card.getBoundingClientRect().top;
                });

                const stopIndex = itinerary.findIndex(it => it.locality_id === localityId);
                if (stopIndex === -1) itinerary.push(hotspot);
                else itinerary.splice(stopIndex, 1);
                markItineraryDirty();
                renderResultsView();
                updateMap();

                // FLIP: animate to new positions
                const newContainer = document.getElementById("results-view-container");
                const cardsToAnimate = [];
                newContainer.querySelectorAll(".hotspot-card[data-locality-id]").forEach(card => {
                    const oldTop = oldPositions[card.dataset.localityId];
                    if (oldTop === undefined) return;
                    const newTop = card.getBoundingClientRect().top;
                    const delta = oldTop - newTop;
                    if (Math.abs(delta) < 1) return;
                    card.style.transition = "none";
                    card.style.transform = `translateY(${delta}px)`;
                    cardsToAnimate.push(card);
                });
                // Force reflow so the inverted position is committed
                if (cardsToAnimate.length) cardsToAnimate[0].offsetHeight;
                cardsToAnimate.forEach(card => {
                    card.style.transition = "transform 1s ease";
                    card.style.transform = "";
                    card.addEventListener("transitionend", () => {
                        card.style.transition = "";
                    }, { once: true });
                });
            }
        });
    });

    container.querySelectorAll(".exclude-btn").forEach(btn => {
        btn.addEventListener("click", (e) => {
            e.preventDefault();
            e.stopPropagation();
            const localityId = parseInt(btn.dataset.localityId);
            excludedLocalityIds.push(localityId);
            // Bring back as many results as were loaded
            runOptimization(Math.max(getResultsCount(), nextResultsOffset(data)));
        });
    });

    document.getElementById("expand-all-btn").addEventListener("click", () => {
        container.querySelectorAll(".hotspot-card[data-locality-id] .hotspot-body").forEach(b => b.classList.add("open"));
    });
    document.getElementById("collapse-all-btn").addEventListener("click", () => {
        container.querySelectorAll(".hotspot-card[data-locality-id] .hotspot-body").forEach(b => b.classList.remove("open"));
    });
}

function getGeoFilterParams() {
    const params = new URLSearchParams();
    if (searchMode === "region") {
        const counties = Array.from(selectedCounties);
        const states = Array.from(selectedStates);
        const countries = Array.from(selectedCountries);
        if (counties.length > 0) {
            params.set("state_counties", counties.join(","));
        } else if (states.length > 0) {
            params.set("states", states.join(","));
            countries.forEach(c => params.append("countries", c)); // some countries share state names
        } else if (countries.length > 0) {
            countries.forEach(c => params.append("countries", c));
        } else if (selectedMajorRegion) {
            params.set("major_region", selectedMajorRegion);
        }
    }
    return params;
}

async function fetchHotspotSuggestions(query) {
    const params = getGeoFilterParams();
    params.set("q", query);
    if (getDataSettings().exclude_synthetic) params.set("exclude_synthetic", "true");
    try {
        const resp = await fetch(`/api/search-hotspots?${params.toString()}`);
        const results = await resp.json();
        renderHotspotSearchDropdown(results);
    } catch {
        const dropdown = document.getElementById("hotspot-search-dropdown");
        if (dropdown) dropdown.classList.remove("open");
    }
}

function renderHotspotSearchDropdown(results) {
    const dropdown = document.getElementById("hotspot-search-dropdown");
    if (!dropdown) return;
    dropdown.innerHTML = "";
    activeHotspotSearchIndex = -1;

    // Filter out hotspots already in itinerary
    const filtered = results.filter(r => !itinerary.some(it => it.locality_id === r.locality_id));

    if (filtered.length === 0) {
        dropdown.scrollTop = 0;
        dropdown.classList.remove("open");
        return;
    }

    filtered.forEach(r => {
        const item = document.createElement("div");
        item.className = "hotspot-search-dropdown-item";
        item.innerHTML = `${r.locality}<span class="hotspot-search-county">${r.county || regionName(r.state) || ""}</span>`;
        item.addEventListener("mousedown", (e) => {
            e.preventDefault();
            selectHotspotFromSearch(r);
        });
        dropdown.appendChild(item);
    });
    dropdown.classList.add("open");
}

async function selectHotspotFromSearch(summary) {
    const input = document.getElementById("hotspot-search-input");
    const dropdown = document.getElementById("hotspot-search-dropdown");
    if (input) input.value = "";
    if (dropdown) { dropdown.scrollTop = 0; dropdown.classList.remove("open"); }

    if (itinerary.some(it => it.locality_id === summary.locality_id)) return;

    const body = {
        locality_id: summary.locality_id,
        start_date: getDateValue("start"),
        end_date: getDateValue("end"),
        confidence: getConfidence(),
        include_recent: false,
    };
    const recentYears = getDataSettings().recent_years;
    if (recentYears) body.recent_years = recentYears;

    if (targetMode === "search" && selectedSpeciesList.length > 0) {
        body.target_species = selectedSpeciesList.map(sp => sp.comName);
    } else {
        body.life_list = lifeList;
    }

    try {
        const resp = await fetch("/api/hotspot-details", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
        });
        if (!resp.ok) return;
        const hotspot = await resp.json();

        if (!itinerary.some(it => it.locality_id === hotspot.locality_id)) {
            startRecentSightings([hotspot]);
            itinerary.push(hotspot);
            markItineraryDirty();
            renderResultsView();
            updateMap();
        }
    } catch (err) {
        console.error("Error fetching hotspot details:", err);
    }
}

function wireHotspotSearch() {
    const input = document.getElementById("hotspot-search-input");
    const dropdown = document.getElementById("hotspot-search-dropdown");
    if (!input) return;

    input.addEventListener("input", () => {
        const q = input.value.trim();
        if (q.length < 3) {
            dropdown.scrollTop = 0;
            dropdown.classList.remove("open");
            return;
        }
        clearTimeout(hotspotSearchTimeout);
        hotspotSearchTimeout = setTimeout(() => fetchHotspotSuggestions(q), 300);
    });

    input.addEventListener("keydown", (e) => {
        const items = dropdown.querySelectorAll(".hotspot-search-dropdown-item");
        if (!items.length) return;

        if (e.key === "ArrowDown") {
            e.preventDefault();
            activeHotspotSearchIndex = Math.min(activeHotspotSearchIndex + 1, items.length - 1);
            items.forEach((el, i) => el.classList.toggle("active", i === activeHotspotSearchIndex));
            items[activeHotspotSearchIndex].scrollIntoView({ block: "nearest" });
        } else if (e.key === "ArrowUp") {
            e.preventDefault();
            activeHotspotSearchIndex = Math.max(activeHotspotSearchIndex - 1, 0);
            items.forEach((el, i) => el.classList.toggle("active", i === activeHotspotSearchIndex));
            items[activeHotspotSearchIndex].scrollIntoView({ block: "nearest" });
        } else if (e.key === "Enter" && activeHotspotSearchIndex >= 0) {
            e.preventDefault();
            items[activeHotspotSearchIndex].dispatchEvent(new MouseEvent("mousedown"));
        }
    });

    input.addEventListener("blur", () => {
        dropdown.scrollTop = 0;
        dropdown.classList.remove("open");
    });

    input.addEventListener("focus", () => {
        const q = input.value.trim();
        if (q.length >= 3 && dropdown.children.length > 0) {
            dropdown.classList.add("open");
        }
    });
}

function renderPlanView() {
    const container = document.getElementById("results-view-container");
    const noun = lastResultsData?.noun || "targets";

    const searchHtml = `
        <div class="hotspot-search">
            <input type="text" id="hotspot-search-input"
                   placeholder="Search for a hotspot to add..."
                   autocomplete="off" />
            <div class="hotspot-search-dropdown" id="hotspot-search-dropdown"></div>
        </div>
    `;

    if (itinerary.length === 0) {
        container.innerHTML = searchHtml + `<div class="empty-state"><p>Add hotspots from the Explore tab or search above to build your itinerary.</p></div>`;
        wireHotspotSearch();
        updateDrivingTime();
        return;
    }

    let html = `
        <div class="section-title-row">
            <div class="section-title">Your Itinerary</div>
            <div class="expand-collapse-btns">
                <button class="expand-collapse-btn" id="expand-all-btn">Expand All</button>
                <button class="expand-collapse-btn" id="collapse-all-btn">Collapse All</button>
            </div>
        </div>
    `;

    html += searchHtml;

    // Calculate marginal gains based on itinerary order
    const cumulativeMiss = {}; // species -> product of (1 - p) for previous stops
    const marginalGains = [];
    itinerary.forEach(h => {
        let gain = 0;
        h.target_species.filter(sp => !seenSpecies.has(sp.common_name)).forEach(sp => {
            const miss = cumulativeMiss[sp.common_name] ?? 1;
            gain += sp.probability * miss;
            cumulativeMiss[sp.common_name] = miss * (1 - sp.probability);
        });
        marginalGains.push(gain);
    });

    itinerary.forEach((h, i) => {

        html += `
            <div class="hotspot-card plan-card" data-locality-id="${h.locality_id}" data-index="${i}">
                <div class="hotspot-header">
                    <span class="drag-handle" title="Drag to reorder">&#9776;</span>
                    <span class="rank">${stopLetter(i)}</span>
                    <span class="name">${h.locality}</span>
                    <span class="gain-group">
                        <span class="gain">+${marginalGains[i].toFixed(2)} marginal ${noun}</span>
                    </span>
                    <button class="remove-itinerary-btn" data-index="${i}" title="Remove from itinerary"></button>
                </div>
                <div class="hotspot-body">
                    <div class="hotspot-meta">
                        ${h.county || regionName(h.state) || ""} &middot;
                        ${h.latitude.toFixed(4)}, ${h.longitude.toFixed(4)} &middot;
                        ${hotspotLinks(h)}
                    </div>
                    ${h.stay_minutes ? `<div class="route-stay">Recommended birding time: ${h.stay_minutes} min</div>` : ""}
                    ${speciesTable(h)}
                </div>
            </div>
        `;
    });

    // Combined species table from itinerary hotspots
    const itineraryMiss = {};
    itinerary.forEach(h => {
        h.target_species.forEach(sp => {
            itineraryMiss[sp.common_name] = (itineraryMiss[sp.common_name] ?? 1) * (1 - sp.probability);
        });
    });
    const combinedProbs = Object.entries(itineraryMiss)
        .map(([name, miss]) => ({ common_name: name, probability: 1 - miss }))
        .filter(sp => sp.probability >= 0.001)
        .sort((a, b) => b.probability - a.probability);

    // Separate seen vs unseen for display ordering
    const unseenCombined = combinedProbs.filter(sp => !seenSpecies.has(sp.common_name));
    const seenCombined = combinedProbs.filter(sp => seenSpecies.has(sp.common_name));

    if (combinedProbs.length > 0) {
        const makeCombinedRow = (sp) => {
            const isSeen = seenSpecies.has(sp.common_name);
            const seenClass = isSeen ? " species-seen" : "";
            const seenCol = activeTripId ? `<td style="text-align:center"><button class="seen-toggle${isSeen ? " checked" : ""}" data-species="${sp.common_name}">${isSeen ? "&#10003;" : ""}</button></td>` : "";
            return `
            <tr class="${seenClass}">
                <td>${sp.common_name}</td>
                <td style="white-space:nowrap">
                    <span class="prob-bar" style="width: ${sp.probability * 100}px"></span>
                    ${(sp.probability * 100).toFixed(1)}%
                </td>
                ${seenCol}
            </tr>`;
        };
        const combinedRows = [...unseenCombined, ...seenCombined].map(makeCombinedRow).join("");
        const seenHeader = activeTripId ? "<th>Seen?</th>" : "";

        html += `
            <div class="section-title" style="margin-top: 1.5rem;">All Potential ${noun === "lifers" ? "Lifers" : "Targets"}</div>
            <div class="hotspot-card">
                <div style="padding: 1rem 1.25rem;">
                    <table>
                        <thead><tr><th>Species</th><th>Combined Probability</th>${seenHeader}</tr></thead>
                        <tbody>${combinedRows}</tbody>
                    </table>
                </div>
            </div>
        `;
    }

    container.innerHTML = html;
    wireHotspotSearch();
    wireSeeAllButtons(container, itinerary);

    // Wire up card interactions
    container.querySelectorAll(".plan-card").forEach(card => {
        const locId = card.dataset.localityId;
        const header = card.querySelector(".hotspot-header");

        header.addEventListener("click", (e) => {
            if (e.target.closest(".drag-handle") || e.target.closest(".remove-itinerary-btn")) return;
            toggleHotspotBody(locId);
        });
        card.addEventListener("mouseenter", () => highlightHotspot(locId, true));
        card.addEventListener("mouseleave", () => highlightHotspot(locId, false));
    });

    // Wire up seen species toggles
    container.querySelectorAll(".seen-toggle").forEach(btn => {
        btn.addEventListener("click", (e) => {
            e.stopPropagation();
            toggleSeenSpecies(btn.dataset.species);
        });
    });

    // Wire up remove buttons
    container.querySelectorAll(".remove-itinerary-btn").forEach(btn => {
        btn.addEventListener("click", (e) => {
            e.stopPropagation();
            const idx = parseInt(btn.dataset.index);
            itinerary.splice(idx, 1);
            markItineraryDirty();
            renderPlanView();
            updateMap();
        });
    });

    // Pointer-based drag and drop reordering
    let dragState = null;

    function getPointerY(e) {
        return e.touches ? e.touches[0].clientY : e.clientY;
    }

    function startDrag(e, handle) {
        e.preventDefault();
        const card = handle.closest(".plan-card");
        const srcIndex = parseInt(card.dataset.index);
        const rect = card.getBoundingClientRect();

        const placeholder = document.createElement("div");
        placeholder.className = "drag-placeholder";
        placeholder.style.height = rect.height + "px";

        card.classList.add("dragging");
        card.style.position = "fixed";
        card.style.top = rect.top + "px";
        card.style.left = rect.left + "px";
        card.style.width = rect.width + "px";
        card.style.zIndex = "1000";

        card.parentNode.insertBefore(placeholder, card);

        isDragging = true;
        container.classList.add("drag-active");
        dragState = { srcIndex, card, placeholder, startY: getPointerY(e), cardTop: rect.top };
        document.addEventListener("mousemove", onDragMove);
        document.addEventListener("mouseup", onDragEnd);
        document.addEventListener("touchmove", onDragMove, { passive: false });
        document.addEventListener("touchend", onDragEnd);
    }

    container.querySelectorAll(".drag-handle").forEach(handle => {
        handle.addEventListener("mousedown", (e) => startDrag(e, handle));
        handle.addEventListener("touchstart", (e) => startDrag(e, handle), { passive: false });
    });

    function onDragMove(e) {
        if (!dragState) return;
        if (e.cancelable) e.preventDefault();
        const { card, placeholder, startY, cardTop } = dragState;

        card.style.top = (cardTop + getPointerY(e) - startY) + "px";

        // Get all siblings that are either non-dragging cards or the placeholder
        const siblings = [...container.querySelectorAll(".plan-card:not(.dragging), .drag-placeholder")];
        const placeholderIdx = siblings.indexOf(placeholder);

        // Check if we should move the placeholder up or down
        let shouldMove = false;
        let movingCard = null;

        // Move up: if cursor is above the midpoint of the sibling before the placeholder
        if (placeholderIdx > 0) {
            const prev = siblings[placeholderIdx - 1];
            const prevRect = prev.getBoundingClientRect();
            if (getPointerY(e) < prevRect.top + prevRect.height / 2) {
                movingCard = prev;
                shouldMove = true;
            }
        }
        // Move down: if cursor is below the midpoint of the sibling after the placeholder
        if (!shouldMove && placeholderIdx < siblings.length - 1) {
            const next = siblings[placeholderIdx + 1];
            const nextRect = next.getBoundingClientRect();
            if (getPointerY(e) > nextRect.top + nextRect.height / 2) {
                movingCard = next;
                shouldMove = true;
            }
        }

        if (shouldMove && movingCard) {
            // FLIP: record position before move
            const oldRect = movingCard.getBoundingClientRect();

            // Move placeholder
            if (siblings.indexOf(movingCard) < placeholderIdx) {
                movingCard.parentNode.insertBefore(placeholder, movingCard);
            } else {
                movingCard.parentNode.insertBefore(placeholder, movingCard.nextSibling);
            }

            // FLIP: animate from old position to new
            const newRect = movingCard.getBoundingClientRect();
            const deltaY = oldRect.top - newRect.top;
            if (deltaY !== 0) {
                movingCard.style.transition = "none";
                movingCard.style.transform = `translateY(${deltaY}px)`;
                movingCard.offsetHeight; // force reflow
                movingCard.style.transition = "transform 0.15s ease";
                movingCard.style.transform = "";
            }
        }
    }

    function onDragEnd() {
        if (!dragState) return;
        document.removeEventListener("mousemove", onDragMove);
        document.removeEventListener("mouseup", onDragEnd);
        document.removeEventListener("touchmove", onDragMove);
        document.removeEventListener("touchend", onDragEnd);

        const { srcIndex, card, placeholder } = dragState;
        isDragging = false;
        container.classList.remove("drag-active");

        // Determine drop index from placeholder position among non-dragging cards
        const cards = [...container.querySelectorAll(".plan-card:not(.dragging)")];
        let dropIndex = cards.length; // default: end
        for (let i = 0; i < cards.length; i++) {
            if (placeholder.compareDocumentPosition(cards[i]) & Node.DOCUMENT_POSITION_FOLLOWING) {
                dropIndex = i;
                break;
            }
        }
        card.classList.remove("dragging");
        card.style.position = "";
        card.style.top = "";
        card.style.left = "";
        card.style.width = "";
        card.style.zIndex = "";

        placeholder.parentNode.insertBefore(card, placeholder);
        placeholder.remove();

        if (srcIndex !== dropIndex) {
            const [moved] = itinerary.splice(srcIndex, 1);
            itinerary.splice(dropIndex, 0, moved);
            markItineraryDirty();
            renderPlanView();
            updateMap();
        }

        dragState = null;
    }

    // Expand/collapse all
    document.getElementById("expand-all-btn").addEventListener("click", () => {
        container.querySelectorAll(".plan-card .hotspot-body").forEach(b => b.classList.add("open"));
    });
    document.getElementById("collapse-all-btn").addEventListener("click", () => {
        container.querySelectorAll(".plan-card .hotspot-body").forEach(b => b.classList.remove("open"));
    });

    updateDrivingTime();
}

function highlightHotspot(localityId, on) {
    if (isDragging) return;

    // Highlight map marker via DOM query
    const inner = document.querySelector(`.map-marker-inner[data-locality-id="${localityId}"]`);
    if (inner) inner.classList.toggle("highlight", on);

    // Highlight hotspot card
    const card = document.querySelector(`.hotspot-card[data-locality-id="${localityId}"]`);
    if (card) card.classList.toggle("highlight", on);
}

function toggleHotspotBody(localityId, scroll) {
    const card = document.querySelector(`.hotspot-card[data-locality-id="${localityId}"]`);
    if (!card) return;
    const body = card.querySelector(".hotspot-body");
    if (body) {
        if (scroll) body.classList.add("open");
        else body.classList.toggle("open");
        if (body.classList.contains("open")) loadOpenedSightings(localityId);
    }

    if (scroll) {
        card.scrollIntoView({ behavior: "smooth", block: "start" });
    }
}

// Confidence level for detection probabilities (Wilson lower bound).
// Remembered per browser; saved trips carry their own value in the request body.
const DEFAULT_CONFIDENCE = 90;
const CONFIDENCE_STORAGE_KEY = "confidence";

function getConfidence() {
    return parseInt(document.getElementById("confidence-select").value) || DEFAULT_CONFIDENCE;
}

function setConfidence(value) {
    const select = document.getElementById("confidence-select");
    select.value = String(value);
    if (!select.value) select.value = String(DEFAULT_CONFIDENCE); // unknown value
}

try {
    setConfidence(localStorage.getItem(CONFIDENCE_STORAGE_KEY) || DEFAULT_CONFIDENCE);
} catch { /* storage unavailable: keep the default */ }
document.getElementById("confidence-select").addEventListener("change", () => {
    try { localStorage.setItem(CONFIDENCE_STORAGE_KEY, String(getConfidence())); } catch { /* ignore */ }
});

// The other advanced settings. Remembered per browser like confidence. Years of data and
// the unofficial hotspots filter are part of the search, so trips and links
// carry them; the number of results is only a display preference.
const DEFAULT_RESULTS_COUNT = 10;
const ADVANCED_STORAGE_KEY = "advanced-settings";
const recentYearsSelect = document.getElementById("recent-years-select");
const resultsCountSelect = document.getElementById("results-count-select");
const excludeSyntheticCheckbox = document.getElementById("exclude-synthetic-checkbox");

function getResultsCount() {
    return parseInt(resultsCountSelect.value) || DEFAULT_RESULTS_COUNT;
}

function setResultsCount(value) {
    resultsCountSelect.value = String(value ?? DEFAULT_RESULTS_COUNT);
    if (!resultsCountSelect.value) resultsCountSelect.value = String(DEFAULT_RESULTS_COUNT); // unknown value
}

// The search request's fields, leaving out any at its default
function getDataSettings() {
    const settings = {};
    const years = parseInt(recentYearsSelect.value);
    if (years) settings.recent_years = years;
    if (excludeSyntheticCheckbox.checked) settings.exclude_synthetic = true;
    return settings;
}

function setDataSettings({ recent_years, exclude_synthetic }) {
    recentYearsSelect.value = String(recent_years ?? "");
    if (recentYearsSelect.selectedIndex < 0) recentYearsSelect.value = ""; // unknown value
    excludeSyntheticCheckbox.checked = exclude_synthetic === true;
    updateAdvancedBadge();
}

// Says how many settings are off their defaults, so a folded panel doesn't
// hide why results changed
function updateAdvancedBadge() {
    const changed = Object.keys(getDataSettings()).length
        + (getResultsCount() !== DEFAULT_RESULTS_COUNT ? 1 : 0)
        + (getConfidence() !== DEFAULT_CONFIDENCE ? 1 : 0);
    const badge = document.getElementById("advanced-settings-badge");
    badge.hidden = changed === 0;
    badge.textContent = `${changed} changed`;
}

try {
    const saved = JSON.parse(localStorage.getItem(ADVANCED_STORAGE_KEY)) || {};
    setResultsCount(saved.results_count);
    setDataSettings(saved);
} catch { /* storage unavailable: keep the defaults */ }
updateAdvancedBadge();
document.getElementById("advanced-settings").addEventListener("change", () => {
    updateAdvancedBadge();
    try {
        localStorage.setItem(ADVANCED_STORAGE_KEY,
            JSON.stringify({ ...getDataSettings(), results_count: getResultsCount() }));
    } catch { /* ignore */ }
});

// Data citation: the EBD release comes from the database the server is using,
// so it stays correct across yearly rebuilds. Falls back to the static text.
fetch("/api/dataset-info")
    .then(r => r.ok ? r.json() : {})
    .then(info => {
        const m = /^rel([A-Z][a-z]{2})-(\d{4})$/.exec(info.release || "");
        if (!m) return;
        const text = `eBird Basic Dataset. Version: EBD_${info.release}. ` +
            `Cornell Lab of Ornithology, Ithaca, New York. ${m[1]} ${m[2]}.`;
        document.querySelectorAll(".ebd-citation").forEach(el => { el.textContent = text; });
    })
    .catch(() => {});

// Species search autocomplete
let allSpecies = []; // loaded from API
let selectedSpeciesList = []; // array of selected species objects
let activeDropdownIndex = -1;

// Set initial button state based on default mode
updateOptimizeBtn();

let speciesFuse = null;
const speciesReady = fetch("/api/species")
    .then(r => r.json())
    .then(data => {
        allSpecies = data;
        speciesFuse = new Fuse(allSpecies, {
            keys: [
                { name: "comName", weight: 2 },
                { name: "sciName", weight: 1 },
                { name: "bandingCodes", weight: 1.5 },
                { name: "comNameCodes", weight: 1.5 },
                { name: "sciNameCodes", weight: 1 },
                { name: "speciesCode", weight: 1 },
            ],
            threshold: 0.4,
            ignoreLocation: true,
        });
    });

const speciesInput = document.getElementById("species-input");
const speciesDropdown = document.getElementById("species-dropdown");

function rankedSearch(query) {
    if (!speciesFuse) return [];
    const code = query.toUpperCase();
    // Exact banding codes first, then exact common name codes, then fuzzy matches.
    // Sorting is stable, so Fuse's order holds within each group.
    const rank = sp => sp.bandingCodes.includes(code) ? 0 : sp.comNameCodes.includes(code) ? 1 : 2;
    return speciesFuse.search(query)
        .map(r => r.item)
        .sort((a, b) => rank(a) - rank(b))
        .slice(0, 20);
}

function renderSpeciesDropdown(matches) {
    speciesDropdown.innerHTML = "";
    activeDropdownIndex = -1;

    if (matches.length === 0) {
        speciesDropdown.classList.remove("open");
        return;
    }

    matches.slice(0, 20).forEach((sp) => {
        const item = document.createElement("div");
        item.className = "species-dropdown-item";
        item.innerHTML = `${sp.comName}<span class="sci-name">${sp.sciName}</span>`;
        item.addEventListener("mousedown", (e) => {
            e.preventDefault();
            selectSpecies(sp);
        });
        speciesDropdown.appendChild(item);
    });
    speciesDropdown.classList.add("open");
}

function selectSpecies(sp) {
    if (selectedSpeciesList.some(s => s.speciesCode === sp.speciesCode)) return;
    selectedSpeciesList.push(sp);
    speciesInput.value = "";
    speciesDropdown.scrollTop = 0;
    speciesDropdown.classList.remove("open");
    renderSpeciesChips();
    updateOptimizeBtn();
}

function removeSpecies(speciesCode) {
    selectedSpeciesList = selectedSpeciesList.filter(s => s.speciesCode !== speciesCode);
    renderSpeciesChips();
    updateOptimizeBtn();
}

function renderSpeciesChips() {
    const container = document.getElementById("species-chips");
    container.innerHTML = "";
    for (const sp of selectedSpeciesList) {
        const chip = document.createElement("span");
        chip.className = "species-chip";
        chip.textContent = sp.comName;
        const btn = document.createElement("button");
        btn.className = "species-chip-remove";
        btn.type = "button";
        btn.innerHTML = "&times;";
        btn.addEventListener("click", () => removeSpecies(sp.speciesCode));
        chip.appendChild(btn);
        container.appendChild(chip);
    }
}

let _speciesSearchTimer = null;
speciesInput.addEventListener("input", () => {
    const q = speciesInput.value.trim();
    if (q.length < 2) {
        clearTimeout(_speciesSearchTimer);
        speciesDropdown.classList.remove("open");
        return;
    }
    clearTimeout(_speciesSearchTimer);
    _speciesSearchTimer = setTimeout(() => {
        const matches = rankedSearch(q);
        renderSpeciesDropdown(matches);
    }, 150);
});

speciesInput.addEventListener("keydown", (e) => {
    const items = speciesDropdown.querySelectorAll(".species-dropdown-item");
    if (!items.length) return;

    if (e.key === "ArrowDown") {
        e.preventDefault();
        activeDropdownIndex = Math.min(activeDropdownIndex + 1, items.length - 1);
        items.forEach((el, i) => el.classList.toggle("active", i === activeDropdownIndex));
        items[activeDropdownIndex].scrollIntoView({ block: "nearest" });
    } else if (e.key === "ArrowUp") {
        e.preventDefault();
        activeDropdownIndex = Math.max(activeDropdownIndex - 1, 0);
        items.forEach((el, i) => el.classList.toggle("active", i === activeDropdownIndex));
        items[activeDropdownIndex].scrollIntoView({ block: "nearest" });
    } else if (e.key === "Enter") {
        e.preventDefault();
        const q = speciesInput.value.trim();
        if (!q) return;
        const matches = rankedSearch(q);
        const idx = activeDropdownIndex >= 0 ? activeDropdownIndex : 0;
        if (matches[idx]) selectSpecies(matches[idx]);
    }
});

speciesInput.addEventListener("blur", () => {
    speciesDropdown.scrollTop = 0;
    speciesDropdown.classList.remove("open");
});

speciesInput.addEventListener("focus", () => {
    const q = speciesInput.value.trim();
    if (q.length >= 2) {
        const matches = rankedSearch(q);
        renderSpeciesDropdown(matches);
    }
});

// ── Changelog popup ──────────────────────────────────────────────────
(() => {
    // Holds the newest release dismissed, not the last one visited.
    const SEEN_KEY = "changelog-seen";
    const isNewUser = !localStorage.getItem("walkthrough-completed");
    const releaseId = entry => entry.version || entry.date;
    let latestRelease = null;

    function appendElement(parent, tag, text) {
        const el = document.createElement(tag);
        // Odd segments were inside backticks.
        text.split("`").forEach((part, i) => {
            if (i % 2) {
                const code = document.createElement("code");
                code.textContent = part;
                el.append(code);
            } else {
                el.append(part);
            }
        });
        parent.append(el);
        return el;
    }

    function dismiss() {
        closeHelpOverlay("changelog-overlay");
        localStorage.setItem(SEEN_KEY, latestRelease);
    }

    document.getElementById("changelog-close").addEventListener("click", dismiss);
    document.getElementById("changelog-overlay").addEventListener("click", (e) => {
        if (e.target === e.currentTarget) dismiss();
    });

    fetch("/api/changelog")
        .then(r => r.ok ? r.json() : [])
        .then(entries => {
            if (!entries.length) return;
            latestRelease = releaseId(entries[0]);
            const seen = localStorage.getItem(SEEN_KEY);
            if (!seen && isNewUser) {
                localStorage.setItem(SEEN_KEY, latestRelease);
                return;
            }
            const seenIndex = entries.findIndex(e => releaseId(e) === seen);
            // Users who predate the popup get only the latest entry.
            const unseen = entries.slice(0, seenIndex === -1 ? 1 : seenIndex);
            if (!unseen.length) return;

            // Merge releases so each heading appears once, always in this order.
            const itemsByTitle = new Map(["Added", "Changed", "Fixed", "Removed"].map(title => [title, []]));
            unseen.flatMap(entry => entry.sections).forEach(({ title, items }) => {
                itemsByTitle.set(title, [...(itemsByTitle.get(title) || []), ...items]);
            });

            const container = document.getElementById("changelog-entries");
            itemsByTitle.forEach((items, title) => {
                if (!items.length) return;
                appendElement(container, "h3", title);
                const list = appendElement(container, "ul", "");
                items.forEach(item => appendElement(list, "li", item));
            });
            openHelpOverlay("changelog-overlay");
        })
        .catch(() => {});
})();

// ── Walkthrough ──────────────────────────────────────────────────────
(function() {
    const STORAGE_KEY = "walkthrough-completed";

    const MOCK_DATA = {
        num_candidate_hotspots: 47,
        num_potential_lifers: 12,
        hotspots: [
            {
                locality_id: 191106, locality: "Central Park", latitude: 40.7829, longitude: -73.9654,
                county: "New York County", state: "US-NY",
                target_species: [
                    { common_name: "Blackburnian Warbler", probability: 0.42, recently_observed: true },
                    { common_name: "Scarlet Tanager", probability: 0.38, recently_observed: true },
                    { common_name: "Rose-breasted Grosbeak", probability: 0.25, recently_observed: false },
                ]
            },
            {
                locality_id: 165143, locality: "Jamaica Bay Wildlife Refuge", latitude: 40.6171, longitude: -73.8255,
                county: "Queens County", state: "US-NY",
                target_species: [
                    { common_name: "American Oystercatcher", probability: 0.55, recently_observed: true },
                    { common_name: "Seaside Sparrow", probability: 0.31, recently_observed: true },
                    { common_name: "Clapper Rail", probability: 0.22, recently_observed: false },
                    { common_name: "Ivory-billed Woodpecker", probability: 0, recently_observed: false },
                ]
            },
            {
                locality_id: 109516, locality: "Prospect Park", latitude: 40.6602, longitude: -73.9690,
                county: "Kings County", state: "US-NY",
                target_species: [
                    { common_name: "Wood Thrush", probability: 0.35, recently_observed: true },
                    { common_name: "Eastern Towhee", probability: 0.28, recently_observed: true },
                ]
            },
        ]
    };

    const steps = [
        {
            selector: ".form-group:has(.target-mode-btn)",
            title: "Choose Your Targets",
            desc: "Search for one or more species...",
            prefer: "right",
            onEnter: "switchToSearch"
        },
        {
            selector: ".form-group:has(.target-mode-btn)",
            title: "Choose Your Targets",
            desc: "...or upload your eBird data to find birds you haven't seen yet, in your life or this year, anywhere or in one region.",
            prefer: "right",
            onEnter: "switchToLifelist"
        },
        {
            selector: ".form-group:has(.target-mode-btn)",
            title: "Choose Your Targets",
            desc: "New to birding? Use Start Fresh to find hotspots with the most species — no eBird account needed.",
            prefer: "right",
            onEnter: "switchToFresh"
        },
        {
            selector: ".form-group:has(.search-mode-btn)",
            title: "Set Your Search Area",
            desc: "Pick major regions, countries, states or counties, or search by driving time: from a starting point, or along a route from one place to another.",
            prefer: "right"
        },
        {
            selector: ".date-row",
            title: "Pick a Date Range",
            desc: "Choose when you're going. Probabilities come from checklists around these dates in past years.",
            prefer: "right"
        },
        {
            selector: "#advanced-settings",
            title: "Advanced Settings",
            desc: "Adjust the confidence level, use only recent years, change how many hotspots you see, or leave out unofficial ones.",
            prefer: "right"
        },
        {
            selector: ".results-mode-toggle",
            title: "Explore & Plan",
            desc: "Switch between Explore mode to browse recommended hotspots, and Plan mode to build a custom itinerary.",
            prefer: "bottom"
        },
        {
            // Only in Explore, once the address holds a search. Otherwise this stop is skipped
            selector: "#copy-link-btn:not([hidden])",
            title: "Share a Search",
            desc: "Copy a link that runs the same search, so you can share it or come back to it later. An uploaded life list stays out of the link.",
            prefer: "bottom"
        },
        {
            selector: ".hotspot-card",
            title: "Hotspot Cards",
            desc: "The green number is how many targets to expect here. Open a card for each bird's odds, recent sighting status, and helpful links.",
            prefer: "left",
            onEnter: "openFirstCard"
        },
        {
            selector: ".add-itinerary-btn",
            title: "Build Your Itinerary",
            desc: "Click + to add a hotspot to your trip, or the check mark to remove it. The blue marginal number on the other cards updates to show what each would still add.",
            prefer: "left",
            onEnter: "switchToExplore"
        },
        {
            selector: ".plan-card",
            title: "Your Itinerary",
            desc: "Drag cards to reorder your stops, or click X to remove one. Each card shows what that stop adds to the ones before it.",
            prefer: "left",
            onEnter: "switchToPlan"
        },
        {
            selector: ".hotspot-search",
            title: "Add Any Hotspot",
            desc: "Already have a spot in mind? Search for it by name and add it to your plan.",
            prefer: "left"
        },
        {
            // Only Plan mode has the driving time, so this never matches the Explore metrics.
            selector: ".metrics:has(#driving-time-value)",
            title: "Your Trip at a Glance",
            desc: "See how many targets to expect across the whole trip, and the driving time between stops.",
            prefer: "left"
        },
        {
            selector: "#trip-save-btn",
            title: "Save Your Trip",
            desc: "Save your itinerary as a named trip, then load it later to check off birds and re-optimize as you go. Trips are saved in this browser only.",
            prefer: "right"
        },
        {
            selector: "#map",
            title: "Interactive Map",
            desc: "Numbers are suggested hotspots and letters are your stops in order. Click a marker to jump to its card.",
            prefer: "left"
        },
        {
            selector: "#theme-toggle",
            title: "Theme Switch",
            desc: "Toggle between light and dark themes.",
            prefer: "right"
        },
        {
            selector: "#learn-more-btn",
            title: "Learn More",
            desc: "Curious about the math? See how fledgling estimates your odds and picks hotspots.",
            prefer: "right"
        },
        {
            selector: "#tour-help-btn",
            title: "Need Help?",
            desc: "You can retake this tour any time by clicking this button.",
            prefer: "right"
        },
        {
            selector: "#discord-btn",
            title: "Questions, comments, or feature requests?",
            desc: "Join the Discord!",
            prefer: "right"
        },
    ];

    // Steps from here on need search results on the page.
    const FIRST_RESULTS_STEP = steps.findIndex(step => step.selector === ".results-mode-toggle");

    let currentStep = 0;
    let currentHighlight = null;
    let spotlight = null; // backdrop cutout in viewport coordinates, null until the first step shows
    let animationFrame = null;

    const SCROLL_MS = 600;
    // The page scrolls on mobile; the sidebar and results scroll separately on desktop.
    const scrollers = [
        document.scrollingElement,
        document.querySelector(".sidebar"),
        document.getElementById("results"),
    ];

    const overlay = document.getElementById("walkthrough-overlay");
    const backdrop = document.getElementById("walkthrough-backdrop");
    const bubble = document.getElementById("walkthrough-bubble");
    const titleEl = document.getElementById("walkthrough-title");
    const descEl = document.getElementById("walkthrough-desc");
    const dotsEl = document.getElementById("walkthrough-dots");
    const btnsEl = document.getElementById("walkthrough-btns");

    function preventScroll(e) { e.preventDefault(); }
    function lockUserScroll() {
        window.addEventListener("wheel", preventScroll, { passive: false });
        window.addEventListener("touchmove", preventScroll, { passive: false });
    }
    function unlockUserScroll() {
        window.removeEventListener("wheel", preventScroll);
        window.removeEventListener("touchmove", preventScroll);
    }

    function startWalkthrough() {
        currentStep = 0;
        spotlight = null;
        overlay.classList.add("open");
        lockUserScroll();
        showStep();
    }

    function cleanupMockResults() {
        if (!mockResultsActive) return;
        mockResultsActive = false;
        lastResultsData = null;
        itinerary = [];
        clearTripDirty(); // the sample hotspots can be added during the tour
        resultsMode = "explore";
        if (map) { map.remove(); map = null; }
        markers = {};
        clearRoute();
        document.getElementById("results").innerHTML =
            '<div class="empty-state"><p>Select your search parameters to get started.</p></div>';
    }

    function endWalkthrough() {
        cancelAnimationFrame(animationFrame);
        overlay.classList.remove("open");
        unlockUserScroll();
        if (currentHighlight) {
            currentHighlight.classList.remove("walkthrough-target-highlight");
            currentHighlight = null;
        }
        cleanupMockResults();
        // Reset target mode back to defaults
        targetMode = "lifelist";
        lifelistSource = "fresh";
        document.querySelectorAll(".target-mode-btn").forEach(b => {
            b.classList.toggle("active", b.dataset.mode === "lifelist");
        });
        document.querySelectorAll(".lifelist-source-btn").forEach(b => {
            b.classList.toggle("active", b.dataset.source === "fresh");
        });
        document.getElementById("target-search-inputs").style.display = "none";
        document.getElementById("target-lifelist-inputs").style.display = "";
        document.getElementById("lifelist-upload-inputs").style.display = "none";
        document.getElementById("lifelist-fresh-inputs").style.display = "";
        updateOptimizeBtn();
        localStorage.setItem(STORAGE_KEY, "true");
    }

    function ensureMockResults() {
        if (mockResultsActive) return;
        // Only inject if there are no real results
        if (lastResultsData) return;
        mockResultsActive = true;
        renderResults(MOCK_DATA);
        // Disable exclude & recalculate links during tour
        document.querySelectorAll(".exclude-btn").forEach(btn => {
            btn.style.pointerEvents = "none";
            btn.style.opacity = "0.4";
        });
    }

    // direction is where to look for the next stop if this one's target is missing.
    function showStep(direction = 1) {
        const step = steps[currentStep];
        cancelAnimationFrame(animationFrame);
        // Read before the step changes the page, which can clamp these.
        const scrollStart = scrollers.map(el => el.scrollTop);

        // Remove previous highlight
        if (currentHighlight) {
            currentHighlight.classList.remove("walkthrough-target-highlight");
        }

        // Inject mock results when we reach the results steps. They stay if the
        // user goes back, since removing them shortens the page and makes it jump.
        if (currentStep >= FIRST_RESULTS_STEP) ensureMockResults();

        // Run step actions
        if (step.onEnter === "switchToSearch") {
            targetMode = "search";
            document.querySelectorAll(".target-mode-btn").forEach(b => {
                b.classList.toggle("active", b.dataset.mode === "search");
            });
            document.getElementById("target-search-inputs").style.display = "";
            document.getElementById("target-lifelist-inputs").style.display = "none";
        } else if (step.onEnter === "switchToLifelist") {
            targetMode = "lifelist";
            lifelistSource = "upload";
            document.querySelectorAll(".target-mode-btn").forEach(b => {
                b.classList.toggle("active", b.dataset.mode === "lifelist");
            });
            document.querySelectorAll(".lifelist-source-btn").forEach(b => {
                b.classList.toggle("active", b.dataset.source === "upload");
            });
            document.getElementById("target-search-inputs").style.display = "none";
            document.getElementById("target-lifelist-inputs").style.display = "";
            document.getElementById("lifelist-upload-inputs").style.display = "";
            document.getElementById("lifelist-fresh-inputs").style.display = "none";
        } else if (step.onEnter === "switchToFresh") {
            targetMode = "lifelist";
            lifelistSource = "fresh";
            document.querySelectorAll(".target-mode-btn").forEach(b => {
                b.classList.toggle("active", b.dataset.mode === "lifelist");
            });
            document.querySelectorAll(".lifelist-source-btn").forEach(b => {
                b.classList.toggle("active", b.dataset.source === "fresh");
            });
            document.getElementById("target-search-inputs").style.display = "none";
            document.getElementById("target-lifelist-inputs").style.display = "";
            document.getElementById("lifelist-upload-inputs").style.display = "none";
            document.getElementById("lifelist-fresh-inputs").style.display = "";
        } else if ((step.onEnter === "switchToExplore" || step.onEnter === "openFirstCard") && mockResultsActive) {
            if (resultsMode !== "explore") {
                resultsMode = "explore";
                document.querySelectorAll(".results-mode-btn").forEach(b => {
                    b.classList.toggle("active", b.dataset.mode === "explore");
                });
                renderResultsView();
                // Re-disable exclude buttons
                document.querySelectorAll(".exclude-btn").forEach(btn => {
                    btn.style.pointerEvents = "none";
                    btn.style.opacity = "0.4";
                });
            }
            if (step.onEnter === "openFirstCard") {
                document.querySelector(".hotspot-card .hotspot-body").classList.add("open");
            }
        } else if (step.onEnter === "switchToPlan" && mockResultsActive) {
            // Ensure hotspots in itinerary for the plan view
            MOCK_DATA.hotspots.slice(0, 2).forEach(h => {
                if (!itinerary.some(it => it.locality_id === h.locality_id)) {
                    itinerary.push(h);
                }
            });
            resultsMode = "plan";
            document.querySelectorAll(".results-mode-btn").forEach(b => {
                b.classList.toggle("active", b.dataset.mode === "plan");
            });
            renderResultsView();
            updateMap(); // letter the stops just added
        }

        const target = document.querySelector(step.selector);

        if (!target) {
            // Skip missing elements
            if (currentStep < steps.length - 1) { currentStep += direction; showStep(direction); }
            else endWalkthrough();
            return;
        }

        target.classList.add("walkthrough-target-highlight");
        currentHighlight = target;
        renderBubble(step);
        moveToTarget(target, step, scrollStart);
    }

    function renderBubble(step) {
        titleEl.textContent = step.title;
        descEl.textContent = step.desc;

        // Step counter
        dotsEl.textContent = `${currentStep + 1} / ${steps.length}`;

        // Buttons
        let btns = "";
        if (currentStep === 0) {
            btns += `<button class="walkthrough-btn skip" id="wt-skip">Skip</button>`;
            btns += `<button class="walkthrough-btn primary" id="wt-next">Next</button>`;
        } else if (currentStep === steps.length - 1) {
            btns += `<button class="walkthrough-btn secondary" id="wt-prev">Back</button>`;
            btns += `<button class="walkthrough-btn primary" id="wt-done">Done</button>`;
        } else {
            btns += `<button class="walkthrough-btn secondary" id="wt-prev">Back</button>`;
            btns += `<button class="walkthrough-btn primary" id="wt-next">Next</button>`;
        }
        btnsEl.innerHTML = btns;

        // Wire buttons
        const skipBtn = document.getElementById("wt-skip");
        const nextBtn = document.getElementById("wt-next");
        const prevBtn = document.getElementById("wt-prev");
        const doneBtn = document.getElementById("wt-done");
        if (skipBtn) skipBtn.addEventListener("click", endWalkthrough);
        if (nextBtn) nextBtn.addEventListener("click", () => { currentStep++; showStep(); });
        if (prevBtn) prevBtn.addEventListener("click", () => { currentStep--; showStep(-1); });
        if (doneBtn) doneBtn.addEventListener("click", endWalkthrough);
    }

    // Scroll to the target while the cutout and bubble glide over to it. One
    // clock drives all three so the cutout stays on the target as it moves.
    function moveToTarget(target, step, scrollStart) {
        // Let the browser work out where each scroller should end up.
        target.scrollIntoView({ block: "center", behavior: "instant" });
        const scrollEnd = scrollers.map(el => el.scrollTop);
        const bubbleEnd = getBubblePosition(target.getBoundingClientRect(), step.prefer, step.mobilePrefer);
        const bubbleStart = spotlight
            ? { top: parseFloat(bubble.style.top), left: parseFloat(bubble.style.left) }
            : bubbleEnd;
        const spotlightStart = spotlight;

        const duration = window.matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : SCROLL_MS;
        const startTime = performance.now();
        const lerp = (from, to, t) => from + (to - from) * t;

        function frame(now) {
            const progress = duration ? Math.min(1, Math.max(0, (now - startTime) / duration)) : 1;
            const t = progress < 0.5 ? 4 * progress ** 3 : 1 - (2 - 2 * progress) ** 3 / 2;

            scrollers.forEach((el, i) => { el.scrollTop = lerp(scrollStart[i], scrollEnd[i], t); });

            const rect = target.getBoundingClientRect();
            const from = spotlightStart || rect;
            spotlight = {
                left: lerp(from.left, rect.left, t),
                top: lerp(from.top, rect.top, t),
                right: lerp(from.right, rect.right, t),
                bottom: lerp(from.bottom, rect.bottom, t),
            };
            cutOutSpotlight();
            bubble.style.top = lerp(bubbleStart.top, bubbleEnd.top, t) + "px";
            bubble.style.left = lerp(bubbleStart.left, bubbleEnd.left, t) + "px";

            if (progress < 1) animationFrame = requestAnimationFrame(frame);
        }
        frame(startTime);
    }

    // The cutout ends where the highlight's ring does, with corners to match.
    function cutOutSpotlight() {
        const pad = 6; // the ring's width
        const r = 12; // the highlight's corner radius plus the ring
        const left = spotlight.left - pad;
        const top = spotlight.top - pad;
        const width = spotlight.right - spotlight.left + 2 * pad;
        const height = spotlight.bottom - spotlight.top + 2 * pad;
        const corner = (x, y) => `a${r} ${r} 0 0 1 ${x} ${y}`;
        backdrop.style.clipPath = `path(evenodd, "M0 0H9999V9999H0Z`
            + `M${left + r} ${top}h${width - 2 * r}${corner(r, r)}v${height - 2 * r}${corner(-r, r)}`
            + `h${2 * r - width}${corner(-r, -r)}v${2 * r - height}${corner(r, -r)}Z")`;
    }

    function getBubblePosition(targetRect, prefer, mobilePrefer) {
        const gap = 14;
        const vw = window.innerWidth;
        const vh = window.innerHeight;
        const bw = Math.min(320, vw - 24);

        // On narrow screens, prefer vertical placement since there's no room beside
        if (vw <= 768) {
            prefer = mobilePrefer || ((vh - targetRect.bottom - gap) >= 150 ? "bottom" : "top");
        }

        // Reset
        bubble.style.maxWidth = bw + "px";

        const bh = bubble.offsetHeight;

        let top, left, arrow;

        if (prefer === "right" && targetRect.right + gap + bw < vw) {
            top = targetRect.top + targetRect.height / 2 - bh / 2;
            left = targetRect.right + gap;
            arrow = "left";
        } else if (prefer === "left" && targetRect.left - gap - bw > 0) {
            top = targetRect.top + targetRect.height / 2 - bh / 2;
            left = targetRect.left - gap - bw;
            arrow = "right";
        } else if (prefer === "bottom" && targetRect.bottom + gap + bh < vh) {
            top = targetRect.bottom + gap;
            left = targetRect.left + targetRect.width / 2 - bw / 2;
            arrow = "top";
        } else if (targetRect.top - gap - bh > 0) {
            top = targetRect.top - gap - bh;
            left = targetRect.left + targetRect.width / 2 - bw / 2;
            arrow = "bottom";
        } else {
            top = targetRect.bottom + gap;
            left = targetRect.left + targetRect.width / 2 - bw / 2;
            arrow = "top";
        }

        // Clamp to viewport
        top = Math.max(8, Math.min(top, vh - bh - 8));
        left = Math.max(8, Math.min(left, vw - bw - 8));

        // Aim the arrow at the target, which the clamping may have moved off the
        // bubble's center, but keep it clear of the rounded corners.
        const aim = (center, size) => Math.max(18, Math.min(center, size - 18)) + "px";
        const vertical = arrow === "top" || arrow === "bottom";
        bubble.style.setProperty("--arrow-pos", vertical
            ? aim((targetRect.left + targetRect.right) / 2 - left, bubble.offsetWidth)
            : aim((targetRect.top + targetRect.bottom) / 2 - top, bh));
        bubble.setAttribute("data-arrow", arrow);
        return { top, left };
    }

    // Close button to dismiss
    document.getElementById("walkthrough-close").addEventListener("click", endWalkthrough);

    // Welcome dialog
    const welcomeOverlay = document.getElementById("walkthrough-welcome-overlay");
    const welcomeSkip = document.getElementById("walkthrough-welcome-skip");
    const welcomeStart = document.getElementById("walkthrough-welcome-start");

    function showWelcome() {
        openHelpOverlay(welcomeOverlay.id);
    }

    function dismissWelcome() {
        closeHelpOverlay(welcomeOverlay.id);
        localStorage.setItem(STORAGE_KEY, "true");
    }

    welcomeSkip.addEventListener("click", dismissWelcome);
    welcomeStart.addEventListener("click", () => {
        closeHelpOverlay(welcomeOverlay.id);
        startWalkthrough();
    });
    welcomeOverlay.addEventListener("click", (e) => {
        if (e.target === e.currentTarget) dismissWelcome();
    });

    // Help button — shows welcome dialog
    document.getElementById("tour-help-btn").addEventListener("click", showWelcome);

    // Auto-start on first visit, unless a shared link is about to show results
    if (!localStorage.getItem(STORAGE_KEY) && !openedFromLink) {
        setTimeout(showWelcome, 500);
    }
})();

// Mobile sidebar toggle
let foldSidebarNow = () => {};
let unfoldSidebar = () => {};
(() => {
    const toggle = document.getElementById("sidebar-toggle");
    const sidebar = document.querySelector(".sidebar");
    const mq = window.matchMedia("(max-width: 768px)");

    function onMediaChange(e) {
        if (e.matches) {
            toggle.hidden = false;
        } else {
            toggle.hidden = true;
            sidebar.classList.remove("collapsed");
            sidebar.style.maxHeight = "";
        }
    }

    function setExpanded() {
        sidebar.classList.remove("collapsed");
        sidebar.style.maxHeight = sidebar.scrollHeight + "px";
        // After transition, remove inline max-height so content can resize naturally
        sidebar.addEventListener("transitionend", function handler() {
            if (!sidebar.classList.contains("collapsed")) sidebar.style.maxHeight = "";
            sidebar.removeEventListener("transitionend", handler);
        });
    }

    function setCollapsed() {
        sidebar.style.maxHeight = sidebar.scrollHeight + "px";
        // Force reflow then collapse
        sidebar.offsetHeight;
        sidebar.classList.add("collapsed");
        sidebar.style.maxHeight = "0";
    }

    toggle.addEventListener("click", () => {
        if (sidebar.classList.contains("collapsed")) {
            setExpanded();
        } else {
            setCollapsed();
        }
    });

    // Auto-collapse after search on mobile
    document.getElementById("optimize-btn").addEventListener("click", () => {
        if (mq.matches && !sidebar.classList.contains("collapsed")) {
            setTimeout(setCollapsed, 300);
        }
    });

    mq.addEventListener("change", onMediaChange);
    onMediaChange(mq);

    // A link that runs a search starts with the form folded away on phones, so
    // it doesn't fill in and then slide shut while the search runs
    foldSidebarNow = () => {
        if (!mq.matches) return;
        sidebar.style.transition = "none";
        sidebar.classList.add("collapsed");
        sidebar.style.maxHeight = "0";
        sidebar.offsetHeight; // apply it before the transition comes back
        sidebar.style.transition = "";
    };
    unfoldSidebar = () => {
        if (mq.matches && sidebar.classList.contains("collapsed")) setExpanded();
    };
})();

// ── Shareable links ──────────────────────────────────────────────────
// The page URL carries the search form's inputs, Grafana style, so a copied
// link reruns the same search live when it opens. Nothing is stored on the
// server: results can drift as the data updates, and the page shows which
// eBird release it used. An uploaded life list never goes in the URL; a link
// made from one opens with Upload Life List selected for the visitor's own.
//
//   species   eBird species code, repeated (By Search). Absent: all species.
//   targets   "lifelist" for a search against an uploaded life list
//   list      "year" for a year list (with targets=lifelist)
//   country   country name, repeated
//   state     state or province name, repeated
//   county    "State:County", repeated
//   lat, lon, minutes, from   driving-time search; from is the place's label
//   lat, lon, from, to_lat, to_lon, to, extra   search along a route; extra
//              is the minutes to spend on stops
//   start, end   MM-DD
//   confidence   detection confidence level
//   years     5 or 10 for only the last that many years. Absent: all years.
//   unofficial   "exclude" to leave out unofficial (synthetic) hotspots
//
// Hotspots removed from results, species marked as seen and "load more" stay
// out of the link: they're one person's edits, not the search.

const COUNTY_SEPARATOR = ":";

function buildSearchQuery({ targetMode, lifelistSource, listType, searchMode, locationName, destName, body, speciesCodes }) {
    if (!body) return "";
    const params = new URLSearchParams();
    if (targetMode === "search") {
        for (const code of speciesCodes || []) params.append("species", code);
    } else if (lifelistSource === "upload") {
        params.set("targets", "lifelist");
        if (listType === "year") params.set("list", "year");
    }
    if (searchMode === "driving" && body.origin_lat != null) {
        params.set("lat", body.origin_lat.toFixed(4));
        params.set("lon", body.origin_lon.toFixed(4));
        if (locationName) params.set("from", locationName);
        params.set("to_lat", body.destination_lat.toFixed(4));
        params.set("to_lon", body.destination_lon.toFixed(4));
        if (destName) params.set("to", destName);
        params.set("extra", body.extra_minutes);
    } else if (searchMode === "driving") {
        params.set("lat", body.center_lat.toFixed(4));
        params.set("lon", body.center_lon.toFixed(4));
        params.set("minutes", body.max_driving_minutes);
        if (locationName) params.set("from", locationName);
    } else {
        if (body.major_region) params.set("region", body.major_region);
        for (const country of body.countries || []) params.append("country", country);
        for (const state of body.states || []) params.append("state", state);
        for (const { state, county } of body.state_counties || []) {
            params.append("county", `${state}${COUNTY_SEPARATOR}${county}`);
        }
    }
    params.set("start", body.start_date.slice(5));
    params.set("end", body.end_date.slice(5));
    params.set("confidence", body.confidence);
    if (body.recent_years) params.set("years", body.recent_years);
    if (body.exclude_synthetic) params.set("unofficial", "exclude");
    // URLSearchParams escapes characters a query string allows as they are
    return params.toString().replace(/%3A/gi, ":").replace(/%2C/gi, ",");
}

// Replace, not push: each search would otherwise add a Back step.
function setPageQuery(query) {
    const url = query ? `${window.location.pathname}?${query}` : window.location.pathname;
    if (url !== window.location.pathname + window.location.search) {
        history.replaceState(history.state, "", url);
    }
}

const LINK_ICON = `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/></svg>`;

// Only in Explore: in Plan it could look like it shares the itinerary. The
// tour's sample results have no link to copy, but still show the button.
function copyLinkButton() {
    const attrs = mockResultsActive ? ' style="pointer-events: none"' : window.location.search ? "" : " hidden";
    return `<button type="button" id="copy-link-btn" class="copy-link-btn"${attrs} aria-label="Copy link to this search"
        title="Copy a link that runs this search. An uploaded life list isn't included.">${LINK_ICON}</button>`;
}

// On the container, since the heading is redrawn with the results
document.getElementById("results").addEventListener("click", (e) => {
    if (e.target.closest("#copy-link-btn")) copySearchLink();
});

// The address holds the last search that ran, so it's the link to copy.
async function copySearchLink() {
    const btn = document.getElementById("copy-link-btn");
    const url = window.location.href;
    let copied = false;
    try {
        await navigator.clipboard.writeText(url);
        copied = true;
    } catch {
        // No clipboard API, as over plain http when testing on a phone
        const area = document.createElement("textarea");
        area.value = url;
        area.setAttribute("readonly", "");
        area.style.position = "fixed";
        area.style.opacity = "0";
        document.body.appendChild(area);
        area.select();
        try { copied = document.execCommand("copy"); } catch { /* fall through */ }
        area.remove();
    }
    if (!copied) {
        window.prompt("Copy this link:", url);
        return;
    }
    btn.classList.add("copied"); // shows "Link copied" beside the icon
    btn.setAttribute("aria-label", "Link copied");
    clearTimeout(btn._resetTimer);
    btn._resetTimer = setTimeout(() => {
        btn.classList.remove("copied");
        btn.setAttribute("aria-label", "Copy link to this search");
    }, 2000);
}

function parseMonthDay(value) {
    const m = /^(\d{1,2})-(\d{1,2})$/.exec(value || "");
    if (!m) return null;
    const month = Number(m[1]);
    const day = Number(m[2]);
    if (month < 1 || month > 12 || day < 1 || day > daysInMonth[month - 1]) return null;
    return { month, day };
}

function setDateSelects(prefix, { month, day }) {
    const monthSel = document.getElementById(`${prefix}-month`);
    monthSel.value = month;
    monthSel.dispatchEvent(new Event("change"));
    document.getElementById(`${prefix}-day`).value = day;
}

function clickToggle(selector) {
    const btn = document.querySelector(selector);
    if (btn && !btn.classList.contains("active")) btn.click();
}

// The link's regions, keeping only those this database has. Needs the region
// lists, so it runs once they load.
function linkRegionBody(params) {
    const countries = params.getAll("country").filter(c => searchAreas[c]);
    const inCountries = state => (countries.length > 0 ? countries : Object.keys(searchAreas))
        .some(c => searchAreas[c][state]);
    const states = params.getAll("state").filter(inCountries);
    const stateCounties = parseLinkCounties(params)
        .filter(p => Object.values(searchAreas).some(c => c[p.state]?.includes(p.county)));
    const body = {};
    if (stateCounties.length > 0) body.state_counties = stateCounties;
    else if (states.length > 0) body.states = states;
    if (stateCounties.length === 0 && countries.length > 0) body.countries = countries;
    else if (body.states) {
        // States alone: select the countries they're in (some share names)
        body.countries = Object.keys(searchAreas).filter(c => states.some(st => searchAreas[c][st]));
    }
    if (Object.keys(body).length === 0 && majorRegions.some(r => r.code === params.get("region"))) {
        body.major_region = params.get("region");
    }
    return body;
}

function parseLinkCounties(params) {
    return params.getAll("county").map(value => {
        const i = value.indexOf(COUNTY_SEPARATOR);
        return i < 0 ? null : { state: value.slice(0, i), county: value.slice(i + 1) };
    }).filter(Boolean);
}

function hasLinkLocation(params, prefix = "") {
    const lat = parseFloat(params.get(`${prefix}lat`));
    const lon = parseFloat(params.get(`${prefix}lon`));
    return Number.isFinite(lat) && Number.isFinite(lon) && Math.abs(lat) <= 90 && Math.abs(lon) <= 180;
}

// Fill the sidebar from a link, all but the species, without waiting for the
// species or region lists, so the search can start as soon as possible. The
// regions go in as the link names them; the server matches names, so one it
// doesn't have just finds nothing. Returns false for a life list search,
// which waits for the visitor's upload.
function applyLinkParams(params) {
    if (params.getAll("species").length > 0) {
        clickToggle('.target-mode-btn[data-mode="search"]');
    } else if (params.get("targets") === "lifelist") {
        clickToggle('.target-mode-btn[data-mode="lifelist"]');
        clickToggle('.lifelist-source-btn[data-source="upload"]');
        if (params.get("list") === "year") clickToggle('.list-type-btn[data-type="year"]');
    }

    if (hasLinkLocation(params) && hasLinkLocation(params, "to_")) {
        const extra = parseInt(params.get("extra"));
        clickToggle('.search-mode-btn[data-mode="driving"]');
        restoreDrivingArea({
            origin_lat: parseFloat(params.get("lat")),
            origin_lon: parseFloat(params.get("lon")),
            destination_lat: parseFloat(params.get("to_lat")),
            destination_lon: parseFloat(params.get("to_lon")),
            extra_minutes: extra >= 1 && extra <= 720 ? extra : 60,
        }, params.get("from"), params.get("to"));
    } else if (hasLinkLocation(params)) {
        const minutes = parseInt(params.get("minutes"));
        clickToggle('.search-mode-btn[data-mode="driving"]');
        restoreDrivingArea({
            center_lat: parseFloat(params.get("lat")),
            center_lon: parseFloat(params.get("lon")),
            max_driving_minutes: minutes >= 1 && minutes <= 480 ? minutes : 20,
        }, params.get("from"));
    } else {
        const stateCounties = parseLinkCounties(params);
        const body = {};
        if (stateCounties.length > 0) body.state_counties = stateCounties;
        else if (params.has("state")) body.states = params.getAll("state");
        if (stateCounties.length === 0 && params.has("country")) body.countries = params.getAll("country");
        if (Object.keys(body).length === 0) body.major_region = params.get("region");
        restoreRegionArea(body);
    }

    const start = parseMonthDay(params.get("start"));
    const end = parseMonthDay(params.get("end"));
    if (start) setDateSelects("start", start);
    if (end) setDateSelects("end", end);
    // Applies to this search only; the visitor's saved setting stays as it was
    if (params.has("confidence")) setConfidence(params.get("confidence"));
    // Absent means the default, not the visitor's own setting
    setDataSettings({
        recent_years: params.get("years"),
        exclude_synthetic: params.get("unofficial") === "exclude",
    });

    updateOptimizeBtn();
    if (targetMode === "lifelist" && lifelistSource === "upload") {
        const status = document.getElementById("file-status");
        status.textContent = "Upload your MyEBirdData.csv to run this search against your own list";
        return false;
    }
    return true;
}

// Species codes need the species list. Codes it doesn't have are dropped.
function applyLinkSpecies(params) {
    for (const code of params.getAll("species")) {
        const sp = allSpecies.find(s => s.speciesCode === code);
        if (sp) selectSpecies(sp);
    }
}

if (openedFromLink) {
    const results = document.getElementById("results");
    const defaultResults = results.innerHTML;
    const runs = applyLinkParams(linkParams);
    // Say what's coming instead of showing the empty page while it loads
    if (runs) {
        results.innerHTML = '<div class="empty-state"><p>Loading the shared search...</p></div>';
        foldSidebarNow();
    }

    const speciesStep = linkParams.has("species")
        ? speciesReady.then(() => applyLinkSpecies(linkParams))
        : Promise.resolve();
    speciesStep
        .then(() => {
            const btn = document.getElementById("optimize-btn");
            if (runs && !btn.disabled) btn.click();
            else if (runs) {
                // Nothing to search with, so show the form again
                results.innerHTML = defaultResults;
                unfoldSidebar();
            }
        })
        .catch(err => {
            console.error("Couldn't open the shared search:", err);
            results.innerHTML = defaultResults;
            unfoldSidebar();
        });

    // Show the link's regions in the region lists once they load
    searchAreasReady
        .then(() => { if (searchMode === "region") restoreRegionArea(linkRegionBody(linkParams)); })
        .catch(() => {});
}
