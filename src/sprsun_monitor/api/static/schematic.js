import { formatNumber, formatUnit, t } from "/static/i18n.js";

// Keep a single set of instruments. Move the equipment and re-route the three
// pipe runs together, without shrinking the desktop labels to phone scale.
const wide = {
  viewBox: "0 0 820 334",
  unit: "32 100", circulator: "292 124", tank: "410 60", home: "630 100",
  supply: "300 88", inlet: "152 290",
  feed: "M212 124H410",
  distribution: "M538 164H630",
  return: "M630 218H596Q582 218 582 232V298Q582 312 568 312H259Q245 312 245 298V230Q245 216 231 216H212",
  arrows: ["translate(350 124)", "translate(586 164)", "translate(412 312) rotate(180)"],
};
const narrow = {
  viewBox: "0 0 340 764",
  unit: "22 60", circulator: "258 84", tank: "164 266", home: "100 572",
  supply: "258 43", inlet: "30 278",
  feed: "M202 84H302Q318 84 318 100V185Q318 201 302 201H64Q48 201 48 217V314Q48 330 64 330H164",
  distribution: "M292 370H302Q318 370 318 386V494Q318 510 302 510H76Q60 510 60 526V620Q60 636 76 636H100",
  return: "M100 690H28Q12 690 12 674V214Q12 198 28 198H34V188",
  arrows: ["translate(106 330)", "translate(60 578) rotate(90)", "translate(12 530) rotate(-90)"],
};

export function createSchematic(root) {
  const byId = id => root.querySelector(`#${id}`);
  const svg = byId("plant");
  let layout;
  let arrowsReversed = false;

  function applyArrows() {
    if (!layout) return;
    const flip = arrowsReversed ? " rotate(180)" : "";
    [...byId("glycol-arrows").children].forEach((arrow, i) => {
      arrow.setAttribute("transform", `${layout.arrows[i]}${flip}`);
    });
  }

  function resize(width) {
    const next = width < 660 ? narrow : wide;
    if (layout === next) return;
    layout = next;
    svg.setAttribute("viewBox", layout.viewBox);
    byId("fan-speed").setAttribute("y", layout === narrow ? 164 : 155);
    for (const id of ["unit", "circulator", "tank", "home", "supply", "inlet"]) {
      byId(id).setAttribute("transform", `translate(${layout[id]})`);
    }
    if (layout === narrow) byId("inlet").setAttribute("transform", `translate(${layout.inlet}) rotate(-90)`);
    for (const id of ["feed", "distribution", "return"]) {
      byId(id).setAttribute("d", layout[id]);
    }
    applyArrows();
  }
  let rafId = 0;
  new ResizeObserver(([entry]) => {
    const width = entry.contentRect.width;
    if (rafId) cancelAnimationFrame(rafId);
    rafId = requestAnimationFrame(() => {
      rafId = 0;
      resize(width);
    });
  }).observe(root);
  const set = (id, value) => { byId(id).textContent = value; };

  return function render(live, paused) {
    const sample = live?.has_data ? live : null;
    const temps = sample?.temperatures;
    const actuators = sample?.actuators;
    const mode = sample?.operating_state;
    // Why the picture is not live, if it is not. `null` means animate the sample.
    const hold = paused ? "frozen" : !live ? "loading" : !mode ? "noData" : sample.is_stale ? "stale" : null;
    const frozen = hold !== null;
    const pump = actuators?.pump_output_pct;
    const running = pump > 0 && mode !== "shutdown";
    const bleed = !frozen && running && mode === "standby" && temps?.dhw_minus_outlet_c > 0;
    const fan = actuators?.fan_rpm;
    const spin = !frozen && mode === "heating" && fan > 0;
    root.dataset.mode = mode || "unknown";
    root.classList.toggle("circulating", running && !frozen);
    root.classList.toggle("bleeding", bleed);
    root.classList.toggle("spinning", spin);
    if (spin) root.style.setProperty("--period", `${600 / fan}s`);
    const defrost = mode === "defrost";
    arrowsReversed = defrost;
    applyArrows();
    byId("valve").classList.toggle("active", defrost || sample?.fc02?.do3_four_way_valve_candidate === true);
    const heater = sample?.fc02?.do6_crank_heater === true;
    byId("crank").classList.toggle("active", heater);
    set("crank-load", heater ? "40 W" : "");

    const direction = hold ?? (pump == null ? "noData" : !running ? "stopped" : bleed ? "bleed" : mode);
    set("heat-direction", t(`loop.${direction}`));
    const celsius = value => formatUnit(value, 1, "°C");
    set("unit-air", t("loop.unitAir", {
      outdoor: celsius(temps?.outdoor_temp_c),
      coil: celsius(temps?.coil_temp_c),
    }));
    set("supply", t("loop.supply", { value: celsius(temps?.outlet_temp_c) }));
    set("inlet", t("loop.inlet", { value: celsius(temps?.inlet_temp_c) }));
    set("tank-temp", celsius(temps?.hot_water_temp_c));
    set("fan-speed", t("loop.fan", { value: formatUnit(fan, 0, "rpm") }));
    set("pump-load", pump == null ? "—" : running ? "93 W" : "0 W");
    set("irradiance", formatUnit(live?.weather?.shortwave_radiation, 0, "W/m²"));
    set("rpm-comp", formatUnit(actuators?.comp_act_speed_rps, 1, "rps"));
    const power = sample?.power_w;
    set("watts", formatUnit(sample?.selected_model === "direct" ? power?.total_w_direct : power?.total_w_vi, 0, "W"));
    set("heat-kw", formatUnit(sample?.cop?.est_thermal_kw, 2, "kW"));
    set("unit-cop", formatNumber(sample?.cop?.est_cop_system, 2));
  };
}
