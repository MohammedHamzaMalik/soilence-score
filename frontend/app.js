const API_BASE = "https://soilence-score.onrender.com";

const statusBanner = document.getElementById("status-banner");
const siteSelect = document.getElementById("site-select");
const panelTitle = document.getElementById("panel-title");
const statScore = document.getElementById("stat-score");
const statConfidence = document.getElementById("stat-confidence");
const statPercentiles = document.getElementById("stat-percentiles");

const map = L.map("map").setView([62.8, 25.5], 5);
L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 18,
  attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap contributors</a>',
}).addTo(map);

const markersByCode = new Map();
let scoreChart = null;

function setBanner(message, isError = false) {
  if (!message) {
    statusBanner.classList.add("hidden");
    return;
  }
  statusBanner.textContent = message;
  statusBanner.classList.remove("hidden");
  statusBanner.classList.toggle("error", isError);
}

function renderChart(scores) {
  const labels = scores.map((s) => s.week_start);
  const indexValues = scores.map((s) => s.score);
  const confValues = scores.map((s) => Math.round((s.confidence || 0) * 100));

  const ctx = document.getElementById("score-chart").getContext("2d");
  if (scoreChart) {
    scoreChart.destroy();
  }

  scoreChart = new Chart(ctx, {
    type: "line",
    data: {
      labels,
      datasets: [
        {
          label: "Conditions Index (0–100)",
          data: indexValues,
          borderColor: "#1f6f54",
          backgroundColor: "rgba(31, 111, 84, 0.12)",
          tension: 0.25,
          fill: true,
          spanGaps: false,
          yAxisID: "y",
        },
        {
          label: "Confidence (%)",
          data: confValues,
          borderColor: "#7a8c85",
          borderDash: [4, 4],
          tension: 0.2,
          pointRadius: 2,
          yAxisID: "y1",
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: "index", intersect: false },
      scales: {
        y: { min: 0, max: 100, title: { display: true, text: "Index (0–100)" } },
        y1: {
          min: 0,
          max: 100,
          position: "right",
          grid: { drawOnChartArea: false },
          title: { display: true, text: "Confidence (%)" },
        },
      },
    },
  });
}

async function selectSite(siteCode, flyTo = false) {
  siteSelect.value = siteCode;
  setBanner("Loading weekly scores...");

  try {
    const res = await fetch(
      `${API_BASE}/scores?site_code=${encodeURIComponent(siteCode)}&start_date=2026-06-01&end_date=2026-08-31&weeks=16`
    );
    if (!res.ok) {
      throw new Error(`HTTP ${res.status}`);
    }
    const data = await res.json();
    const scores = data.scores || [];

    const scoredWeeks = scores.filter((s) => s.score !== null && (s.confidence || 0) > 0);
    const latest = scoredWeeks[scoredWeeks.length - 1] || scores[scores.length - 1];

    if (latest) {
      panelTitle.textContent = `${latest.site_name} (${latest.site_code})`;
      statScore.textContent = latest.score !== null ? `${latest.score} / 100` : `N/A (${latest.components?.reason || "unscored"})`;
      statConfidence.textContent = `${Math.round((latest.confidence || 0) * 100)}%`;
      const mPct = latest.components?.moisture_percentile;
      const pPct = latest.components?.precip_percentile;
      statPercentiles.textContent =
        mPct !== null && mPct !== undefined && pPct !== null && pPct !== undefined
          ? `${Math.round(mPct)}th / ${Math.round(pPct)}th`
          : "—";
    } else {
      panelTitle.textContent = siteCode;
      statScore.textContent = "No data";
      statConfidence.textContent = "—";
      statPercentiles.textContent = "—";
    }

    renderChart(scores);

    const marker = markersByCode.get(siteCode);
    if (marker) {
      marker.openPopup();
      if (flyTo) {
        map.flyTo(marker.getLatLng(), 6, { duration: 0.8 });
      }
    }
    setBanner(null);
  } catch (err) {
    setBanner(`Failed to load scores for ${siteCode}: ${err.message}`, true);
  }
}

async function init() {
  setBanner("Waking up API on Render free tier (cold starts can take up to 60 seconds)...");
  try {
    const res = await fetch(`${API_BASE}/sites`);
    if (!res.ok) {
      throw new Error(`HTTP ${res.status}`);
    }
    const geojson = await res.json();
    const features = geojson.features || [];

    siteSelect.innerHTML = "";
    features.forEach((feat) => {
      const { code, name, region } = feat.properties;
      const [lon, lat] = feat.geometry.coordinates;

      const opt = document.createElement("option");
      opt.value = code;
      opt.textContent = `${name} (${region})`;
      siteSelect.appendChild(opt);

      const marker = L.circleMarker([lat, lon], {
        radius: 8,
        color: "#1f6f54",
        fillColor: "#2e9e78",
        fillOpacity: 0.85,
        weight: 2,
      })
        .addTo(map)
        .bindPopup(`<strong>${name}</strong><br/>${region} (<code>${code}</code>)`);

      marker.on("click", () => selectSite(code, false));
      markersByCode.set(code, marker);
    });

    siteSelect.disabled = false;
    siteSelect.addEventListener("change", (e) => selectSite(e.target.value, true));

    const initialCode = markersByCode.has("fi-joensuu") ? "fi-joensuu" : features[0]?.properties?.code;
    if (initialCode) {
      await selectSite(initialCode, true);
    } else {
      setBanner(null);
    }
  } catch (err) {
    setBanner(`Could not reach Render API (${err.message}). Refresh in a moment if it is still waking up.`, true);
  }
}

init();