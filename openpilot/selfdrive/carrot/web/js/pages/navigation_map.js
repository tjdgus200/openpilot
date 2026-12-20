"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const language = (localStorage.getItem("language") || navigator.language || "ko").split("-")[0];
  const ko = language === "ko";
  const tr = (k, e) => ko ? k : e;
  $("title").textContent = tr("Carrot 내비게이션", "Carrot Navigation");
  $("searchTitle").textContent = tr("목적지 검색", "Find a destination");
  $("search").textContent = tr("검색", "Search");
  $("clear").textContent = tr("Mapbox 목적지 취소", "Clear Mapbox destination");
  const billing = {
    ko: {
      billingTitle: "Mapbox 사용료 안내",
      billingUsage: "Mapbox로 목적지를 검색하거나 경로를 계산할 때, 또는 Mapbox로 지도 타일을 불러올 때 사용료가 발생할 수 있습니다.",
      billingSources: "순정 내비와 휴대전화 내비의 안내 수신, PV5 오프라인 도로 지도 파일 사용에는 Mapbox 요청이 필요하지 않습니다. 안내 출처와 배경 지도 출처는 별개이며, Mapbox 키가 설정되어 있으면 경로 지도에 Mapbox 타일을 사용할 수 있습니다.",
      billingPricing: "Mapbox 공식 요금 보기",
    },
    en: {
      billingTitle: "Mapbox usage may incur charges",
      billingUsage: "Searching for a destination, calculating a route or loading map tiles through Mapbox may incur charges.",
      billingSources: "Receiving built-in or phone navigation guidance and using the PV5 offline road map file do not require Mapbox requests. The background map has a separate source and may use Mapbox tiles when a Mapbox key is configured.",
      billingPricing: "View official Mapbox pricing",
    },
    zh: {
      billingTitle: "使用 Mapbox 可能产生费用",
      billingUsage: "通过 Mapbox 搜索目的地、计算路线或加载地图瓦片可能产生费用。",
      billingSources: "接收原车或手机导航的引导信息，以及使用 PV5 离线道路地图文件，均无需请求 Mapbox。底图来源与导航引导来源相互独立，配置 Mapbox 密钥后，路线地图可使用 Mapbox 瓦片。",
      billingPricing: "查看 Mapbox 官方定价",
    },
  };
  for (const [id, label] of Object.entries(ko ? billing.ko : language === "zh" ? billing.zh : billing.en)) $(id).textContent = label;
  $("note").textContent = tr("키 등록 후 목적지를 검색하고 선택하세요. 선택한 위치는 현재 주행 세션에만 사용되며, 주행이 끝나거나 장치가 재시작되면 지워집니다. 경로 지도는 주행 화면이 켜져 있고 현재 위치와 안내 경로가 있을 때 표시됩니다. 외부 내비 안내가 우선이며, 연결이 끝나면 현재 주행의 Mapbox 목적지를 사용합니다.", "After saving your Public key, search for and select a destination. The selected place is used only for the current drive and is cleared when the drive ends or the device restarts. The route map needs the driving screen, a current position and route guidance. External navigation takes priority; the current drive's Mapbox destination resumes after it disconnects.");
  async function api(path, options) {
    const response = await fetch(`/api/navigation/${path}`, {...options, cache:"no-store"});
    const value = await response.json();
    if (!response.ok) throw new Error(value.error || `HTTP ${response.status}`);
    return value;
  }
  function current(value) { $("current").textContent = value.destination?.place_name || tr("현재 목적지 없음", "No current destination"); }
  $("form").addEventListener("submit", async (event) => {
    event.preventDefault(); $("search").disabled = true; $("results").replaceChildren();
    $("status").textContent = tr("검색 중…", "Searching…");
    try {
      const value = await api(`search?q=${encodeURIComponent($("query").value.trim())}`);
      for (const place of value.results) {
        const row = document.createElement("li"), button = document.createElement("button");
        button.textContent = place.place_name;
        button.addEventListener("click", async () => {
          button.disabled = true;
          try { current(await api("destination", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(place)}));
            $("status").textContent = tr("현재 주행 목적지로 설정했습니다. GPS와 지도 수신을 기다립니다.", "Destination set for this drive. Waiting for GPS and map data.");
          } catch (error) { $("status").textContent = error.message; }
          finally { button.disabled = false; }
        }); row.append(button); $("results").append(row);
      }
      $("status").textContent = value.results.length ? tr("목적지를 선택하세요.", "Select a destination.") : tr("검색 결과 없음", "No results.");
    } catch (error) { $("status").textContent = error.message; }
    finally { $("search").disabled = false; }
  });
  $("clear").addEventListener("click", async () => { try { current(await api("destination", {method:"DELETE"})); $("status").textContent = ""; } catch (error) { $("status").textContent = error.message; } });
  api("destination").then(current).catch((error) => { $("status").textContent = error.message; });
  let imageUrl;
  function waiting(message) {
    $("map").hidden = true; $("map").removeAttribute("src");
    if (imageUrl) URL.revokeObjectURL(imageUrl); imageUrl = undefined;
    $("mapStatus").hidden = false; $("mapStatus").textContent = message;
  }
  waiting(tr("현재 위치와 목적지를 확인하고 있습니다.", "Checking position and destination."));
  async function refresh() {
    if (!document.hidden) {
      try {
        const response = await fetch("/api/navigation/map.png", {cache:"no-store"});
        if (response.status !== 200 && response.status !== 204) throw new Error("waiting");
        const reasons = {
          ready: tr("Nav 모델 지도 · 실시간 경로", "Nav model map · Live route"),
          tiles: tr("지도 데이터를 받지 못했습니다. Mapbox 키와 네트워크를 확인하세요.", "Map data unavailable. Check your Mapbox key and network."),
          tiles_access_denied: tr("comma 지도 서비스가 접근을 거부했습니다. 설정 → 네트워크 → Mapbox에서 Public 키를 등록하세요. PV5에서는 오프라인 도로 지도 파일도 사용할 수 있습니다.", "The comma map service denied access. Add a Public key in Settings → Network → Mapbox. On a PV5, you can also use an offline road map file."),
          local_tiles: tr("PV5 오프라인 도로 지도를 읽을 수 없습니다. 현재 지역을 포함하는 정상 PMTiles 파일인지 확인하세요.", "Unable to read the PV5 offline road map. Check that the PMTiles file is valid and covers this area."),
          route: tr("아래에서 목적지를 검색·선택하거나 외부 네비의 안내를 시작하세요. 키 등록만으로는 경로 지도가 표시되지 않습니다.", "Search for and select a destination below, or start external navigation guidance. Saving keys alone does not display a route map."),
          offroad: tr("차량의 주행 화면이 켜지면 경로 지도를 표시합니다. 먼저 아래에서 목적지를 선택하세요.", "The route map is available when the vehicle's driving screen is active. Select a destination below first."),
          waiting: tr("지도 서비스를 기다리는 중입니다. 목적지와 현재 위치를 확인하세요.", "Waiting for the map service. Check your destination and current position."),
          position: tr("현재 GPS 위치를 기다리는 중입니다.", "Waiting for a current GPS position."),
          instruction: tr("현재 경로의 안내를 기다리는 중입니다.", "Waiting for current route instructions."),
          route_position: tr("현재 위치가 안내 경로에서 벗어나 있습니다.", "Current position is away from the route."),
          route_match: tr("순정 내비 안내에 맞는 주변 도로를 확인하고 있습니다.", "Matching stock navigation guidance to nearby map roads."),
          slow: tr("지도 로딩 중입니다. 잠시 기다려 주세요.", "Loading map data. Please wait."),
        };
        const reason = response.headers.get("X-Nav-Map-Status");
        if (response.status === 200 && reason === "ready") {
          const next = URL.createObjectURL(await response.blob());
          $("map").src = next; if (imageUrl) URL.revokeObjectURL(imageUrl); imageUrl = next;
          $("map").hidden = false; $("mapStatus").hidden = true;
        } else {
          waiting(reasons[reason] || reasons.waiting);
        }
      } catch (_) { waiting(tr("지도 상태를 받지 못했습니다. 차량과의 연결을 확인하세요.", "Unable to read map status. Check your connection to the vehicle.")); }
    }
    setTimeout(refresh, 500);
  }
  refresh();
})();
