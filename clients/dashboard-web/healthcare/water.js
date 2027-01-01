
let waterIsUpdating = false;

function setWaterStatus(message, isError = false) {
  const statusEl = document.getElementById("waterStatus");
  if (!statusEl) return;
  statusEl.textContent = message || "";
  statusEl.style.color = isError ? "#ff8a8a" : "rgba(255, 255, 255, 0.72)";
}

function setWaterTotal(totalMl) {
  const totalEl = document.getElementById("waterTotalValue");
  const btnEl = document.getElementById("waterBtnValue");
  const text = `${Number(totalMl || 0)} ml`;
  if (totalEl) totalEl.textContent = text;
  if (btnEl) btnEl.textContent = text;
}

async function loadWaterToday() {
  try {
    const data = await api.get("/water/today");
    setWaterTotal(data.water_total || 0);
    setWaterStatus("");
  } catch (error) {
    console.error("Error loading water total:", error);
    setWaterStatus("Could not load water total", true);
  }
}

async function addWater(amountMl) {
  if (waterIsUpdating) return;

  waterIsUpdating = true;
  setWaterStatus("Updating...");

  try {
    const data = await api.post("/water/drink", {
      water_increase: amountMl,
      water_event: "quick_add",
    });
    setWaterTotal(data.water_total || 0);
    setWaterStatus(`+${amountMl} ml added`);
    window.healthIndex?.refresh();
  } catch (error) {
    console.error("Error updating water:", error);
    setWaterStatus("Could not update water", true);
  } finally {
    waterIsUpdating = false;
  }
}

document.addEventListener("DOMContentLoaded", () => {
  const addButtons = document.querySelectorAll(".water-add-btn");
  addButtons.forEach((button) => {
    button.addEventListener("click", () => {
      const amount = Number(button.dataset.ml || 0);
      if (amount > 0) {
        addWater(amount);
      }
    });
  });

  loadWaterToday();
  const healthcareTab = document.getElementById("tab6");
  healthcareTab?.addEventListener("change", () => {
    if (!healthcareTab.checked) return;
    loadWaterToday();
    window.healthIndex?.refresh();
  });
});
