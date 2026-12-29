(() => {
  const tg = window.Telegram && window.Telegram.WebApp;
  const $ = (id) => document.getElementById(id);
  const currency = new Intl.NumberFormat("ru-RU", {
    style: "currency",
    currency: "RUB",
    maximumFractionDigits: 0,
  });
  const orderCurrency = new Intl.NumberFormat("ru-RU", {
    style: "currency", currency: "RUB", maximumFractionDigits: 2, minimumFractionDigits: 0,
  });
  const reportCategoryLabels = {
    high_demand: "Высокий спрос",
    low_demand: "Мало заказов",
    airport_queue: "Очередь в аэропорту",
    few_cars: "Мало машин",
    low_activity: "Низкая активность",
    many_orders: "Много заказов",
    few_couriers: "Мало курьеров",
    many_couriers: "Курьеров больше спроса",
    long_wait: "Долгое ожидание",
    restaurant_busy: "Задержка в ресторане",
    pickup_delay: "Ожидание заказа",
    order_problem: "Проблема с заказом",
    delivery_problem: "Проблема с доставкой",
    traffic: "Пробка",
    accident: "ДТП",
    road_closure: "Перекрытие дороги",
  };
  const reportCategories = {
    taxi: [
      "high_demand", "low_demand", "airport_queue", "few_cars",
      "traffic", "accident", "road_closure",
    ],
    courier: [
      "high_demand", "low_activity", "many_orders", "long_wait",
      "few_couriers", "many_couriers",
      "restaurant_busy", "pickup_delay", "order_problem", "delivery_problem",
      "traffic", "accident", "road_closure",
    ],
  };
  const hasTelegramAuth = Boolean(tg && tg.initData);
  let workType = "taxi";
  let availableWorkTypes = [];
  let period = "day";
  let financeTab = "summary";
  let reviewOrders = false;
  let dashboardRequest = 0;
  let ordersRequest = 0;
  let mapLayer = "forecast";
  let districtGroups = [];
  let districtCenters = {};
  let districtBoundaries = {};
  let yandexMapsApiKey = null;
  let yandexMapsPromise = null;
  let coefficientMap = null;
  let coefficientMapHasInitialBounds = false;
  let coefficientAreas = null;
  let coefficientMapDataSignature = null;
  let coefficientMapRenderVersion = 0;
  let coefficientMapViewportSize = "";
  let currentSubscription = null;
  const selectedPlanId = "premium";
  let subscriptionPromoTimer;
  let subscriptionPromoRequest;
  let subscriptionPromoQuote;
  let subscriptionPaymentSubmitting = false;
  let paymentBaselinePaidUntil = 0;
  let watchedDistricts = [];
  let paymentInProgress = false;
  let activeShift = null;
  let completingActiveShiftId = null;
  let manualShiftRequestKey = null;
  let activeShiftRequest = 0;
  let activeShiftTimerId = null;
  let editingShiftId = null;
  let newsKind = "news";
  let newsCategory = "";
  let currentPartnerRegister = null;

  function updateTelegramSafeAreaInsets() {
    const safeArea = tg && tg.safeAreaInset;
    const contentSafeArea = tg && tg.contentSafeAreaInset;
    ["top", "right", "bottom", "left"].forEach((edge) => {
      const safeInset = Math.max(0, Number(safeArea && safeArea[edge]) || 0);
      const contentInset = Math.max(0, Number(contentSafeArea && contentSafeArea[edge]) || 0);
      document.documentElement.style.setProperty(
        `--telegram-safe-area-${edge}`,
        `${Math.max(safeInset, contentInset)}px`,
      );
    });
  }

  function updateAppViewportHeight() {
    const visualViewport = window.visualViewport;
    const visualHeight = visualViewport && visualViewport.height;
    const telegramHeight = tg && tg.viewportHeight;
    const height = visualHeight || telegramHeight || window.innerHeight;
    const viewportGap = window.innerHeight - Math.min(
      visualHeight || Infinity, telegramHeight || Infinity, window.innerHeight,
    );
    const activeElement = document.activeElement;
    const isEditable = activeElement instanceof HTMLElement
      && activeElement.matches(
        "input:not([type=button]):not([type=submit]):not([type=reset]):not([type=checkbox]):not([type=radio]), textarea, select",
      )
      && !activeElement.disabled
      && !activeElement.readOnly;
    const keyboardOpen = isEditable && viewportGap > 120;
    document.documentElement.classList.toggle("keyboard-open", keyboardOpen);
    if (height > 0) {
      document.documentElement.style.setProperty(
        "--app-viewport-height",
        `${Math.round(height)}px`,
      );
    }
  }

  updateAppViewportHeight();
  window.addEventListener("resize", updateAppViewportHeight);
  window.addEventListener("orientationchange", updateAppViewportHeight);
  document.addEventListener("focusin", updateAppViewportHeight);
  document.addEventListener("focusout", () => {
    window.requestAnimationFrame(updateAppViewportHeight);
  });
  if (window.visualViewport) {
    window.visualViewport.addEventListener("resize", updateAppViewportHeight);
    window.visualViewport.addEventListener("scroll", updateAppViewportHeight);
  }

  if (tg) {
    tg.ready();
    tg.expand();
    updateAppViewportHeight();
    if (typeof tg.requestSafeArea === "function") tg.requestSafeArea();
    if (typeof tg.requestContentSafeArea === "function") tg.requestContentSafeArea();
    updateTelegramSafeAreaInsets();
    if (tg.setHeaderColor) tg.setHeaderColor("#0e1013");
    if (tg.setBackgroundColor) tg.setBackgroundColor("#0e1013");
    if (tg.onEvent) {
      tg.onEvent("safeAreaChanged", updateTelegramSafeAreaInsets);
      tg.onEvent("contentSafeAreaChanged", updateTelegramSafeAreaInsets);
      tg.onEvent("viewportChanged", () => {
        updateAppViewportHeight();
        updateTelegramSafeAreaInsets();
        fitCoefficientMapToViewportIfResized();
      });
    }
  }
  const headers = hasTelegramAuth
    ? { "X-Telegram-Init-Data": tg.initData }
    : {};

  function showToast(message) {
    const toast = $("toast");
    toast.textContent = message;
    toast.classList.add("visible");
    window.setTimeout(() => toast.classList.remove("visible"), 3000);
  }

  function premiumOffer(access) {
    return access.plans?.find(plan => plan.id === selectedPlanId && plan.price_rub === 299);
  }

  function hasPlanFeature(feature) {
    return Boolean(
      currentSubscription
      && Array.isArray(currentSubscription.features)
      && currentSubscription.features.includes(feature)
    );
  }

  function renderSubscriptionPlans(access) {
    const container = $("subscription-plans");
    container.replaceChildren();
    const plan = premiumOffer(access);
    $("subscription-consent").checked = false;
    if (!plan) {
      $("subscribe-button").disabled = true;
      $("subscription-message").textContent = "Обнови MOVENTA, чтобы проверить стоимость подписки.";
      return;
    }
    const card = document.createElement("article");
    card.className = "subscription-plan selected";
    card.dataset.planId = plan.id;
    const heading = document.createElement("strong");
    heading.textContent = plan.name;
    const description = document.createElement("p");
    description.textContent = "Карта, прогноз до 120 минут при наличии данных, наблюдения, погода, расширенная аналитика и уведомления.";
    card.append(heading, description);
    container.appendChild(card);
    updateSubscriptionSelection(access);
  }

  function currentPromoQuote() {
    const code = $("subscription-promo-code").value.trim();
    return subscriptionPromoQuote?.input === code && subscriptionPromoQuote.plan_id === selectedPlanId
      ? subscriptionPromoQuote : null;
  }

  function updateSubscriptionSelection(access) {
    const selected = premiumOffer(access);
    if (!selected) {
      $("subscribe-button").disabled = true;
      return;
    }
    const promoInput = $("subscription-promo-code");
    const hasPromo = Boolean(promoInput.value.trim());
    promoInput.disabled = subscriptionPaymentSubmitting;
    $("subscription-promo-check").disabled = subscriptionPaymentSubmitting;
    $("subscription-close").disabled = subscriptionPaymentSubmitting;
    const quote = currentPromoQuote();
    const base = orderCurrency.format(selected.price_rub);
    const payable = quote ? orderCurrency.format(quote.amount_kopeks / 100) : base;
    $("subscription-promo-check").hidden = !hasPromo;
    const period = selected.period_days || 30;
    const recurringAvailable = Boolean(access.auto_renew_available);
    const renewing = access.status === "paid" && access.auto_renew;
    promoInput.closest(".field").hidden = renewing;
    $("subscription-price-amount").closest(".subscription-price").hidden = renewing;
    $("subscription-price-amount").textContent = payable;
    $("subscription-period-label").textContent =
      access.status === "paid" && access.paid_until
        ? `${period} дней после текущего периода`
        : `${period} дней · ${recurringAvailable ? "автопродление" : "продление вручную"}`;
    const renewalNote = "Автопродление по действующим условиям — "
      + orderCurrency.format(access.renewal_price_rub ?? access.price_rub) + " за 30 дней.";
    $("subscription-price-note").textContent = renewing ? renewalNote : hasPromo && !quote
      ? "Показана цена без промокода. Для оплаты дождись подтверждения кода или очисти поле."
      : recurringAvailable
        ? `Первый платёж — ${payable}. Автопродление — ${base} раз в 30 дней. Его можно отключить в профиле.`
        : `Разовая оплата ${payable} через защищённую страницу ЮKassa. Автоматических списаний нет.`;
    $("subscription-renewal-term").textContent = renewing ? renewalNote : recurringAvailable
      ? `${selected.name} стоит ${base} за 30 дней. Подтверждая оплату, я соглашаюсь сохранить способ оплаты и разрешить списания этой суммы раз в 30 дней.`
      : `${selected.name} стоит ${payable} за 30 дней. Оплата разовая. Новый период оформляется вручную.`;
    $("subscription-cancel-term").hidden = !recurringAvailable;
    $("subscription-consent-detail").textContent = recurringAvailable
      ? `подтверждаю первый платёж ${payable} за тариф ${selected.name} и автопродление за ${base}.`
      : `подтверждаю разовую оплату тарифа ${selected.name} за ${payable}.`;
    $("subscribe-button-label").textContent =
      `${access.status === "paid" ? "Продлить" : "Оформить"} ${selected.name} · ${payable}`;
    $("subscribe-button").disabled =
      (hasPromo && !quote) || subscriptionPaymentSubmitting || paymentInProgress
      || (access.status === "paid" && access.auto_renew) || !$("subscription-consent").checked;
    $("subscribe-button").hidden = access.status === "paid" && access.auto_renew;
    $("subscription-consent").closest(".subscription-consent").hidden =
      access.status === "paid" && access.auto_renew;
    $("subscription-cancel-button").hidden =
      !(recurringAvailable && access.status === "paid" && access.auto_renew);
  }

  function showSubscriptionScreen(subscription = currentSubscription) {
    const access = subscription || {};
    $("subscription-title").textContent =
      access.status === "paid" ? "Тариф активен" : "Все возможности";
    $("subscription-status").textContent =
      access.status === "paid" && access.paid_until
        ? `${access.plan_name} активен до ${new Date(access.paid_until * 1000).toLocaleDateString("ru-RU")}.`
        : "На Free доступны профиль, дневник смен и базовая статистика.";
    renderSubscriptionPlans(access);
    openSubscriptionDialog();
    scheduleSubscriptionPromoCheck();
  }

  function renderProfileSubscription(access) {
    const badge = $("profile-subscription-badge");
    const info = $("profile-subscription-info");
    const button = $("profile-subscription-button");
    const endDate = (timestamp) => new Date(timestamp * 1000).toLocaleDateString("ru-RU");
    button.hidden = !access;
    $("profile-tier").textContent = access?.plan_name || "—";
    if (!access) {
      badge.textContent = "Недоступно";
      info.textContent = "Доступны Free и Premium.";
      return;
    }

    if (access.status === "admin") {
      badge.textContent = "Администратор";
      badge.className = "subscription-badge";
      info.textContent = "У тебя постоянный доступ ко всем функциям MOVENTA.";
      button.hidden = true;
    } else if (access.status === "paid") {
      badge.textContent = access.plan_name || "Активна";
      badge.className = "subscription-badge";
      info.textContent = access.auto_renew
        ? `Доступ до ${endDate(access.paid_until)}. Автопродление — ${access.renewal_price_rub ?? access.price_rub} ₽ за 30 дней.`
        : `Доступ до ${endDate(access.paid_until)}. Продление — вручную.`;
      $("profile-subscription-button-label").textContent =
        access.auto_renew ? "Управлять тарифом" : "Продлить подписку";
    } else {
      badge.textContent = "Free";
      badge.className = "subscription-badge trial";
      info.textContent = "Бесплатно: профиль, дневник смен и базовая статистика.";
      $("profile-subscription-button-label").textContent = "Открыть Premium";
    }
  }

  function showError(error) {
    if (error.status === 402) return;
    if (error.status === 401) {
      showToast(hasTelegramAuth
        ? "Не удалось подтвердить вход. Закрой приложение и открой его заново — если не поможет, напиши в поддержку через /support."
        : "Telegram не передал данные. Отправь боту /start и открой Mini App кнопкой под новым сообщением.");
    } else {
      showToast(error.message || "Не удалось выполнить запрос. Попробуй ещё раз.");
    }
  }

  function subscriptionPaymentConflictMessage(responseText) {
    const messages = {
      "Your subscription is already active":
        "По данным сервера, подписка уже активна. Обнови профиль и проверь срок действия тарифа.",
      "Subscription is already active with auto-renewal":
        "Автопродление уже включено. Управляй подпиской в профиле.",
      "A pending payment already exists for another plan":
        "Предыдущий счёт выставлен по старой цене. Для оплаты Premium за 299 ₽ дождись окончания срока счёта или обратись в /paysupport.",
      "A previous payment requires support verification":
        "Статус прежнего счёта требует проверки. Обратись в /paysupport перед повторной оплатой.",
      "A pending payment already exists for another amount":
        "Уже есть неоплаченный счёт на другую сумму. Дождись истечения счёта. Если он не исчезает, обратись в /paysupport.",
      "Promo price changed":
        "Цена по промокоду изменилась. Проверь новую сумму и подтверди оплату заново.",
      "A pending payment already exists with another promo code":
        "Уже создан неоплаченный счёт с другим промокодом. Заверши его или дождись истечения, затем повтори попытку.",
      "An active subscription can only be extended on its current plan":
        "Активную подписку можно продлить только на текущем тарифе.",
      "Платёж уже выполнен. Обнови профиль.":
        "Платёж уже прошёл. Обнови профиль, чтобы проверить доступ.",
    };
    return messages[responseText.trim()]
      || "Не удалось создать счёт из-за текущего состояния подписки. Обнови профиль и попробуй снова.";
  }

  async function api(path, options = {}) {
    const { returnConflict = false, ...fetchOptions } = options;
    if (!hasTelegramAuth) {
      const error = new Error("Telegram authorization is required");
      error.status = 401;
      throw error;
    }
    const read = !fetchOptions.method || fetchOptions.method === "GET";
    const controller = read && !fetchOptions.signal ? new AbortController() : null;
    const timeout = controller ? window.setTimeout(() => controller.abort(), 15000) : null;
    let response;
    try {
      response = await fetch(path, {
        ...(read && { cache: "no-store" }),
        ...fetchOptions,
        ...(controller && { signal: controller.signal }),
        headers: { ...headers, ...(fetchOptions.headers || {}) },
      });
    } catch (error) {
      if (error.name === "AbortError") throw new Error("Сервер не ответил вовремя. Попробуй ещё раз.");
      if (navigator.onLine === false) throw new Error("Нет подключения. Данные формы остаются на экране.");
      throw new Error("Нет связи с MOVENTA. Проверь подключение и попробуй ещё раз.");
    } finally {
      if (timeout !== null) window.clearTimeout(timeout);
    }
    if (returnConflict && response.status === 409) return response;
    if (!response.ok) {
      const paymentConflict = response.status === 409
        && path === "/api/subscription/payment";
      const responseText = paymentConflict ? await response.text() : "";
      const error = new Error(
        response.status === 400
          ? "Проверь данные и обязательные поля."
          : response.status === 403
            ? "Сначала заполни профиль: укажи имя и вид работы."
          : response.status === 409 && path.startsWith("/api/reports")
            ? "Ты недавно уже отправлял такое сообщение. Попробуй позже."
          : response.status === 429 && path.startsWith("/api/reports")
            ? "Лимит сообщений на сегодня достигнут. Попробуй позже."
          : response.status === 409 && path === "/api/privacy/delete"
            ? "Автоматическое удаление сейчас недоступно. Можно зарегистрировать запрос на удаление в разделе «Помощь»."
          : response.status === 409 && path === "/api/subscription/cancel-renewal"
            ? "Автопродление уже отключено."
          : paymentConflict
            ? subscriptionPaymentConflictMessage(responseText)
          : response.status === 409
            ? "Не удалось выполнить действие из-за текущего состояния аккаунта."
          : "Сервис временно недоступен. Попробуй ещё раз.",
      );
      error.status = response.status;
      if (response.status === 402) showSubscriptionScreen();
      throw error;
    }
    return response;
  }

  async function localDistrictFromLocation(setStatus, fallbackOnTelegramFailure = false) {
    if (!window.isSecureContext) throw new Error("Геолокация доступна только в защищённом приложении.");
    const consents = await (await api("/api/privacy/consents")).json();
    if (!consents.geolocation.accepted) {
      throw new Error("Выбери район вручную или разреши геолокацию в разделе «Правовая информация».");
    }
    if (!Object.keys(districtCenters).length) {
      const result = await fetch("/static/district-centers.json");
      if (!result.ok) throw new Error("Справочник районов недоступен. Выбери район вручную.");
      districtCenters = (await result.json()).districts || {};
    }
    setStatus("Разреши доступ к геопозиции на устройстве.");
    const manager = tg && tg.LocationManager;
    const browserLocation = () => new Promise((resolve) => {
      if (!navigator.geolocation) {
        resolve(null);
        return;
      }
      navigator.geolocation.getCurrentPosition(({ coords }) => resolve(coords), () => resolve(null),
        { enableHighAccuracy: false, timeout: 12000, maximumAge: 0 });
    });
    let location = null;
    if (manager && (!tg.isVersionAtLeast || tg.isVersionAtLeast("8.0"))
        && typeof manager.init === "function" && typeof manager.getLocation === "function") {
      location = await new Promise((resolve) => {
        const timer = window.setTimeout(() => resolve(null), 12000);
        manager.init(() => manager.getLocation((value) => {
          window.clearTimeout(timer);
          resolve(value);
        }));
      });
      if (!location && fallbackOnTelegramFailure) location = await browserLocation();
    } else {
      location = await browserLocation();
    }
    if (!location || typeof location.latitude !== "number" || typeof location.longitude !== "number"
        || !Number.isFinite(location.latitude) || !Number.isFinite(location.longitude)) {
      throw new Error("Координаты недоступны. Выбери район вручную.");
    }
    let nearest = null;
    Object.entries(districtCenters).forEach(([district, point]) => {
      const distance = Math.hypot((Number(point.lat) - location.latitude) * 111,
        (Number(point.lon) - location.longitude) * 67);
      if (Number.isFinite(distance) && (!nearest || distance < nearest.distance)) nearest = { district, distance };
    });
    if (!nearest || nearest.distance > 45) throw new Error("Не найден район на карте Москвы. Выбери его вручную.");
    return nearest.district;
  }

  async function detectCurrentDistrict() {
    $("location-context").hidden = false;
    const name = $("current-district-name");
    const status = $("current-district-status");
    if (!name || !status) return;
    name.textContent = "Определяем район…";
    try {
      const district = await localDistrictFromLocation((message) => { status.textContent = message; }, true);
      name.textContent = district;
      $("overview-district").textContent = `Москва · ${district}`;
      status.textContent = "Определено по геопозиции · можно обновить";
      $("district-groups").querySelectorAll(".district-row").forEach((card) => {
        card.classList.toggle("current-location-district", card.dataset.district === district);
      });
    } catch (error) {
      name.textContent = "Не удалось определить район";
      status.textContent = error.message;
    }
  }

  async function loadMapResources() {
    if (!hasPlanFeature("map")) return;
    try {
      const [centersResponse, boundariesResponse, mapConfigResponse] = await Promise.all([
        fetch("/static/district-centers.json"),
        fetch("/static/district-boundaries.json"),
        api("/api/map-config"),
      ]);
      if (!centersResponse.ok || !boundariesResponse.ok || !mapConfigResponse.ok) {
        throw new Error("Не удалось загрузить настройки карты.");
      }
      const [mapData, boundaries, mapConfig] = await Promise.all([
        centersResponse.json(),
        boundariesResponse.json(),
        mapConfigResponse.json(),
      ]);
      districtCenters = mapData.districts || {};
      districtBoundaries = boundaries.districts || {};
      yandexMapsApiKey = mapConfig.yandex_maps_api_key || "";
      renderCoefficientMap(districtGroups);
      if (currentForecast) renderAfterDeliveryRecommendation(currentForecast);
    } catch (error) {
      if (error.status === 401 || error.status === 402) throw error;
      showMapError(
        "Не удалось загрузить данные карты. Проверь интернет и попробуй снова.",
        () => loadMapResources().catch(showError),
      );
      throw error;
    }
  }

  let marketRequest = 0;
  let reportsRequest = 0;
  let goalsRequest = 0;

  async function refreshMarketStats() {
    const request = ++marketRequest;
    if (!hasPlanFeature("map")) return;
    const query = new URLSearchParams({ work_type: workType });
    const response = await api(`/api/districts?${query}`, { cache: "no-store" });
    const data = await response.json();
    if (request === marketRequest) renderDistricts(data.district_groups);
  }

  async function loadDriverReports() {
    const request = ++reportsRequest;
    if (!hasPlanFeature("observations")) {
      renderDriverReports([]);
      return;
    }
    const query = new URLSearchParams({ work_type: workType });
    const response = await api(`/api/reports?${query}`, { cache: "no-store" });
    const data = await response.json();
    if (request === reportsRequest) renderDriverReports(data.reports || []);
  }

  async function loadCityWeather() {
    if (!hasPlanFeature("weather")) {
      const badge = $("city-weather");
      badge.textContent = "Погода · Premium";
      badge.classList.add("unavailable");
      return;
    }
    const data = await (await api("/api/weather", { cache: "no-store" })).json();
    // Если прогноз уже показал погоду из Open-Meteo, не перетираем её
    if (forecastWeatherApplied) return;
    const badge = $("city-weather");
    badge.textContent = data.ok
      ? `${data.text} · wttr.in`
      : `${data.text} · погода недоступна`;
    badge.classList.toggle("unavailable", !data.ok);
  }

  async function loadAdminUsers(userId = "") {
    const suffix = userId
      ? `?user_id=${encodeURIComponent(userId)}`
      : "";
    const response = await api(`/api/admin/users${suffix}`);
    return (await response.json()).users || [];
  }

  async function loadAdminPanel(number = ++sectionRequest) {
    if (!hasTelegramAuth || !sections.admin) return;
    const read = async (name) => (await api("/api/admin/" + name)).json();
    let summary, users, reports, partnerOverview, partnerRegister, gamification, news;
    try {
      summary = await read("summary");
      if (number !== sectionRequest) return;
      [users, { reports = [] }, partnerOverview, partnerRegister, gamification, news] = await Promise.all([
        loadAdminUsers(), read("reports"), read("partners"), read("partners/register"),
        read("gamification"), read("news"),
      ]);
    } catch (error) {
      if (number !== sectionRequest) return;
      if (error.status !== 401 && error.status !== 403) throw error;
      sections.admin = false;
      updateProfilePrivileges();
      return;
    }
    if (number !== sectionRequest || !sections.admin) return;
    renderAdminPanel(
      summary,
      reports,
      partnerOverview,
      partnerRegister,
      gamification,
      news,
      users,
    );
  }

  async function savePartnerAdminAction(payload, signal) {
    const response = await fetch("/api/admin/partners", {
      method: "POST",
      signal,
      headers: { ...headers, "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!response.ok && payload.action === "create_promo") {
      const { error: reason } = await response.json().catch(() => ({}));
      const messages = {
        inactive_partner: "Укажи Telegram ID активного партнёра из списка выше.",
        duplicate_promo: "Этот промокод уже существует.",
        invalid_promo: "Проверь Telegram ID, длину промокода и процент скидки.",
      };
      const access = {
        401: "Не удалось подтвердить вход. Открой Mini App заново из Telegram.",
        403: "У этого аккаунта нет доступа к созданию промокодов.",
      };
      throw new Error(access[response.status] || messages[reason]
        || "Сервер не подтвердил создание. Проверь список промокодов перед повтором.");
    }
    if (!response.ok) {
      throw new Error((await response.text()) || "Не удалось сохранить партнёра.");
    }
    return response.json();
  }

  async function saveAdminNewsAction(payload) {
    const response = await fetch("/api/admin/news", {
      method: "POST",
      headers: { ...headers, "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!response.ok) {
      throw new Error((await response.text()) || "Не удалось сохранить публикацию.");
    }
    return response.json();
  }

  function createGamificationForm(kind, title, keyName, keyValue, fields) {
    const form = document.createElement("form");
    form.className = "admin-config-form";
    form.dataset.gamificationForm = kind;
    const heading = document.createElement("strong");
    heading.className = "admin-config-title";
    heading.textContent = title;
    form.appendChild(heading);

    const key = document.createElement("input");
    key.type = "hidden";
    key.name = keyName;
    key.value = String(keyValue);
    form.appendChild(key);

    fields.forEach((field) => {
      const label = document.createElement("label");
      label.className = field.type === "checkbox"
        ? "admin-config-toggle"
        : "admin-config-field";
      const caption = document.createElement("span");
      caption.textContent = field.label;
      const input = field.options
        ? document.createElement("select")
        : document.createElement("input");
      input.name = field.name;
      if (field.options) {
        field.options.forEach(([value, optionLabel]) => {
          const option = document.createElement("option");
          option.value = value;
          option.textContent = optionLabel;
          option.selected = String(field.value) === value;
          input.appendChild(option);
        });
      } else {
        input.type = field.type || "text";
        if (input.type === "checkbox") {
          input.checked = Boolean(field.value);
        } else {
          input.value = String(field.value ?? "");
          if (field.min !== undefined) input.min = String(field.min);
          if (field.max !== undefined) input.max = String(field.max);
          if (field.maxLength !== undefined) input.maxLength = field.maxLength;
          input.required = field.required !== false;
        }
      }
      label.append(caption, input);
      form.appendChild(label);
    });

    const save = document.createElement("button");
    save.className = "text-button";
    save.type = "submit";
    save.textContent = "Сохранить";
    form.appendChild(save);
    return form;
  }

  function createPartnerRewardRuleForm(rule) {
    const form = document.createElement("form");
    form.className = "admin-config-form admin-partner-rule-form";
    form.dataset.ruleId = rule ? String(rule.id) : "";
    const heading = document.createElement("strong");
    heading.className = "admin-config-title";
    heading.textContent = rule
      ? `Правило #${rule.id} · ${rule.city || "все города"}`
      : "Новое правило";
    form.appendChild(heading);
    const dateField = (timestamp) => {
      if (timestamp === null || timestamp === undefined) return "";
      const date = new Date(Number(timestamp) * 1000);
      return [
        date.getUTCFullYear(),
        String(date.getUTCMonth() + 1).padStart(2, "0"),
        String(date.getUTCDate()).padStart(2, "0"),
      ].join("-");
    };
    const fields = [
      {
        name: "ambassador_user_id",
        label: "Telegram ID партнёра (пусто — все)",
        type: "number",
        min: 1,
        value: rule ? rule.ambassador_user_id : "",
        required: false,
      },
      {
        name: "city",
        label: "Город (пусто — все города)",
        value: rule ? rule.city : "",
        maxLength: 100,
        required: false,
      },
      {
        name: "discount_percent",
        label: "Скидка, %",
        type: "number",
        min: 0,
        max: 100,
        value: rule ? rule.discount_percent : 15,
      },
      {
        name: "reward_rubles",
        label: "Вознаграждение, ₽",
        type: "number",
        min: 0,
        max: 21474836.47,
        step: "0.01",
        value: rule ? (rule.reward_kopeks / 100).toFixed(2) : "0.00",
      },
      {
        name: "valid_from",
        label: "Действует с (необязательно)",
        type: "date",
        value: rule ? dateField(rule.valid_from) : "",
        required: false,
      },
      {
        name: "valid_until",
        label: "Действует до (необязательно)",
        type: "date",
        value: rule ? dateField(rule.valid_until) : "",
        required: false,
      },
      {
        name: "first_payment_only",
        label: "Применять к первому платежу",
        type: "checkbox",
        value: rule ? rule.first_payment_only : true,
      },
      {
        name: "renewal_reward",
        label: "Применять к продлению",
        type: "checkbox",
        value: rule ? rule.renewal_reward : false,
      },
      {
        name: "active",
        label: "Правило активно",
        type: "checkbox",
        value: rule ? rule.active : true,
      },
      {
        name: "reason",
        label: "Причина изменения",
        value: "",
        maxLength: 1000,
      },
    ];
    fields.forEach((field) => {
      const label = document.createElement("label");
      label.className = field.type === "checkbox"
        ? "admin-config-toggle"
        : "admin-config-field";
      const caption = document.createElement("span");
      caption.textContent = field.label;
      const input = document.createElement("input");
      input.name = field.name;
      input.type = field.type || "text";
      if (input.type === "checkbox") {
        input.checked = Boolean(field.value);
      } else {
        input.value = String(field.value ?? "");
        if (field.min !== undefined) input.min = String(field.min);
        if (field.max !== undefined) input.max = String(field.max);
        if (field.step !== undefined) input.step = field.step;
        if (field.maxLength !== undefined) input.maxLength = field.maxLength;
        input.required = field.required !== false;
      }
      label.append(caption, input);
      form.appendChild(label);
    });
    const save = document.createElement("button");
    save.className = "text-button";
    save.type = "submit";
    save.textContent = rule ? "Сохранить правило" : "Создать правило";
    form.appendChild(save);
    return form;
  }

  function renderAdminGamification(config) {
    const actions = {
      expense_added: "Добавлен расход",
      forecast_view: "Просмотр прогноза",
      shift_report: "Отчёт о смене",
      goal_set: "Установлена цель",
      courier_shift_report: "Отчёт о доставке",
    };
    const workTypes = [
      ["all", "Все направления"],
      ["taxi", "Такси"],
      ["courier", "Доставка"],
    ];
    const setForms = (containerId, items, renderForm) => {
      const container = $(containerId);
      container.replaceChildren();
      if (!items.length) {
        const empty = document.createElement("p");
        empty.className = "empty-note";
        empty.textContent = "Настроек пока нет.";
        container.appendChild(empty);
        return;
      }
      items.forEach((item) => container.appendChild(renderForm(item)));
    };

    setForms("admin-xp-settings", config.xp_settings || [], (item) =>
      createGamificationForm(
        "save_xp_setting",
        actions[item.action] || item.action,
        "event_action",
        item.action,
        [
          { name: "xp", label: "XP за действие", type: "number", min: 0, max: 2147483647, value: item.xp },
          { name: "daily_limit", label: "Лимит в день", type: "number", min: 0, max: 2147483647, value: item.daily_limit },
          { name: "active", label: "Начислять XP", type: "checkbox", value: item.active },
        ],
      ),
    );
    setForms("admin-xp-levels", config.levels || [], (item) =>
      createGamificationForm(
        "save_level",
        `Уровень ${item.level}`,
        "level",
        item.level,
        [
          { name: "title", label: "Название", value: item.title, maxLength: 50, required: true },
          { name: "min_xp", label: "XP для уровня", type: "number", min: 0, max: 2147483647, value: item.min_xp },
        ],
      ),
    );
    setForms("admin-achievements", config.achievements || [], (item) =>
      createGamificationForm(
        "save_achievement",
        item.title,
        "slug",
        item.slug,
        [
          { name: "title", label: "Название", value: item.title, maxLength: 100, required: true },
          { name: "description", label: "Описание", value: item.description, maxLength: 500, required: false },
          { name: "work_type", label: "Направление", options: workTypes, value: item.work_type },
          { name: "target_count", label: "Цель", type: "number", min: 1, max: 1000000, value: item.target_count },
          { name: "xp_reward", label: "Награда XP", type: "number", min: 0, max: 2147483647, value: item.xp_reward },
          { name: "hidden", label: "Скрыто до открытия", type: "checkbox", value: item.hidden },
          { name: "active", label: "Активно", type: "checkbox", value: item.active },
        ],
      ),
    );
    setForms("admin-gamification-tasks", config.tasks || [], (item) =>
      createGamificationForm(
        "save_task",
        item.title,
        "task_id",
        item.id,
        [
          { name: "title", label: "Название", value: item.title, maxLength: 100, required: true },
          { name: "description", label: "Описание", value: item.description, maxLength: 500, required: false },
          { name: "work_type", label: "Направление", options: workTypes, value: item.work_type },
          {
            name: "period",
            label: "Период",
            options: [["daily", "Ежедневно"], ["weekly", "Еженедельно"]],
            value: item.period,
          },
          {
            name: "event_action",
            label: "Действие",
            options: Object.entries(actions).map(([value, label]) => [value, label]),
            value: item.action,
          },
          { name: "target_count", label: "Цель", type: "number", min: 1, max: 1000000, value: item.target_count },
          { name: "xp_reward", label: "Награда XP", type: "number", min: 0, max: 2147483647, value: item.xp_reward },
          { name: "active", label: "Активно", type: "checkbox", value: item.active },
        ],
      ),
    );
  }

  function renderPartnerRegister(register) {
    currentPartnerRegister = register;
    $("admin-partner-register-week").value = register.week_start;
    $("admin-partner-register-export").disabled = !register.payouts.length;
    $("admin-partner-register-summary").textContent =
      `${register.week_start} — ${register.week_end} · МСК · Выплачено: ${currency.format(register.total_kopeks / 100)} · ${register.payout_count} выплат · ${register.partner_count} партнёров`;
    const partnersContainer = $("admin-partner-register-partners");
    partnersContainer.replaceChildren();
    if (!register.partners.length) {
      const emptyPartners = document.createElement("p");
      emptyPartners.className = "empty-note";
      emptyPartners.textContent = "Выплат по партнёрам за эту неделю нет.";
      partnersContainer.appendChild(emptyPartners);
    }
    register.partners.forEach((partner) => {
      const card = document.createElement("article");
      card.className = "admin-report";
      const heading = document.createElement("strong");
      heading.textContent =
        `Партнёр Telegram ID ${partner.ambassador_user_id} · ${currency.format(partner.amount_kopeks / 100)}`;
      const meta = document.createElement("p");
      meta.className = "admin-report-meta";
      meta.textContent = `${partner.payout_count} выплат за неделю`;
      card.append(heading, meta);
      partnersContainer.appendChild(card);
    });
    const container = $("admin-partner-register");
    container.replaceChildren();
    if (!register.payouts.length) {
      const empty = document.createElement("p");
      empty.className = "empty-note";
      empty.textContent = "За эту неделю подтверждённых выплат нет.";
      container.appendChild(empty);
      return;
    }
    register.payouts.forEach((payout) => {
      const card = document.createElement("article");
      card.className = "admin-report";
      const heading = document.createElement("strong");
      heading.textContent =
        `Выплата №${payout.id} · ${currency.format(payout.amount_kopeks / 100)}`;
      const meta = document.createElement("p");
      meta.className = "admin-report-meta";
      meta.textContent =
        `Партнёр Telegram ID ${payout.ambassador_user_id} · ${new Date(payout.paid_at * 1000).toLocaleString("ru-RU", { timeZone: "Europe/Moscow" })} · ${payout.item_count} начислений`;
      card.append(heading, meta);
      if (payout.items.length) {
        const details = document.createElement("details");
        const summary = document.createElement("summary");
        summary.textContent = "Показать начисления";
        details.appendChild(summary);
        payout.items.forEach((item) => {
          const entry = document.createElement("p");
          entry.className = "admin-report-meta";
          entry.textContent =
            `${item.payment_ref} · ${currency.format(item.amount_kopeks / 100)}`;
          details.appendChild(entry);
        });
        card.appendChild(details);
      }
      container.appendChild(card);
    });
  }

  function renderPartnerManagement(overview) {
    const ambassadorsContainer = $("admin-ambassadors");
    ambassadorsContainer.replaceChildren();
    const ambassadors = overview.ambassadors || [];
    if (!ambassadors.length) {
      const empty = document.createElement("p");
      empty.className = "empty-note";
      empty.textContent = "Партнёры ещё не добавлены.";
      ambassadorsContainer.appendChild(empty);
    }
    ambassadors.forEach((ambassador) => {
      const card = document.createElement("article");
      card.className = "admin-report";
      const heading = document.createElement("strong");
      const displayName = ambassador.display_name
        ? ` · ${ambassador.display_name}`
        : "";
      heading.textContent = `Партнёр Telegram ID ${ambassador.user_id}${displayName}`;
      const meta = document.createElement("p");
      meta.className = "admin-report-meta";
      meta.textContent = ambassador.active ? "Активен" : "Отключён";
      const button = document.createElement("button");
      button.className = "text-button";
      button.type = "button";
      button.dataset.ambassadorUserId = String(ambassador.user_id);
      button.dataset.active = String(!ambassador.active);
      button.textContent = ambassador.active ? "Отключить" : "Включить";
      card.append(heading, meta, button);
      ambassadorsContainer.appendChild(card);
    });

    const promosContainer = $("admin-partner-promos");
    promosContainer.replaceChildren();
    const promoCodes = overview.promo_codes || [];
    if (!promoCodes.length) {
      const empty = document.createElement("p");
      empty.className = "empty-note";
      empty.textContent = "Промокоды ещё не созданы.";
      promosContainer.appendChild(empty);
    }
    promoCodes.forEach((promo) => {
      const form = document.createElement("form");
      form.className = "admin-config-form";
      form.dataset.promoCode = promo.code;
      const heading = document.createElement("strong");
      heading.className = "admin-config-title";
      heading.textContent =
        `${promo.code} · партнёр Telegram ID ${promo.ambassador_user_id}`;
      const discountLabel = document.createElement("label");
      discountLabel.className = "admin-config-field";
      discountLabel.textContent = "Скидка, %";
      const discount = document.createElement("input");
      discount.type = "number";
      discount.name = "discount_percent";
      discount.min = "0";
      discount.max = "100";
      discount.step = "1";
      discount.required = true;
      discount.value = String(promo.discount_percent);
      discountLabel.appendChild(discount);
      const activeLabel = document.createElement("label");
      activeLabel.className = "admin-config-toggle";
      const activeText = document.createElement("span");
      activeText.textContent = promo.ambassador_active
        ? "Промокод активен"
        : "Промокод активен (партнёр отключён)";
      const active = document.createElement("input");
      active.type = "checkbox";
      active.name = "active";
      active.checked = Boolean(promo.active);
      activeLabel.append(activeText, active);
      const reasonLabel = document.createElement("label");
      reasonLabel.className = "admin-config-field";
      reasonLabel.textContent = "Причина изменения";
      const reason = document.createElement("input");
      reason.type = "text";
      reason.name = "reason";
      reason.maxLength = 500;
      reason.required = true;
      reasonLabel.appendChild(reason);
      const save = document.createElement("button");
      save.className = "text-button";
      save.type = "submit";
      save.textContent = "Сохранить промокод";
      form.append(heading, discountLabel, activeLabel, reasonLabel, save);
      promosContainer.appendChild(form);
    });
  }

  function renderAdminNews(news) {
    const categories = news.categories || [];
    const activeCategories = categories.filter((category) => category.active);
    const postForm = $("admin-news-post-form");
    const categorySelect = postForm.elements.category_slug;
    categorySelect.replaceChildren();
    activeCategories.forEach((category) => {
      categorySelect.append(new Option(category.title, category.slug));
    });
    postForm.querySelector('button[type="submit"]').disabled =
      activeCategories.length === 0;

    const categoriesContainer = $("admin-news-categories");
    categoriesContainer.replaceChildren();
    categories.forEach((category) => {
      const card = document.createElement("article");
      card.className = "admin-report";
      const title = document.createElement("strong");
      title.textContent = category.title;
      const meta = document.createElement("p");
      meta.className = "admin-report-meta";
      meta.textContent =
        `${category.slug} · ${category.audience} · ${category.active ? "активна" : "отключена"}`;
      const edit = document.createElement("button");
      edit.className = "text-button";
      edit.type = "button";
      edit.dataset.editNewsCategory = category.slug;
      edit.dataset.title = category.title;
      edit.dataset.audience = category.audience;
      edit.dataset.sortOrder = String(category.sort_order);
      edit.dataset.active = String(Boolean(category.active));
      edit.textContent = "Изменить";
      card.append(title, meta, edit);
      categoriesContainer.appendChild(card);
    });

    const container = $("admin-news-submissions");
    container.replaceChildren();
    const submissions = news.submissions || [];
    if (!submissions.length) {
      const empty = document.createElement("p");
      empty.className = "empty-note";
      empty.textContent = "Предложений на модерацию нет.";
      container.appendChild(empty);
      return;
    }

    submissions.forEach((submission) => {
      const card = document.createElement("article");
      card.className = "admin-report";
      const title = document.createElement("strong");
      title.textContent = submission.title;
      const summary = document.createElement("p");
      summary.className = "admin-report-meta";
      summary.textContent = submission.summary;
      const author = document.createElement("p");
      author.className = "admin-report-meta";
      author.textContent =
        `${submission.preferred_name || "Пользователь"} · ${submission.category_slug}`;
      card.append(title, summary, author);

      const image = createNewsImage(submission.image_url, submission.title);
      if (image) card.appendChild(image);
      const sourceUrl = getSafeWebUrl(submission.source_url);
      if (sourceUrl) {
        const source = document.createElement("a");
        source.className = "text-button";
        source.href = sourceUrl;
        source.target = "_blank";
        source.rel = "noopener noreferrer";
        source.textContent = "Открыть источник";
        card.appendChild(source);
      }

      const comment = document.createElement("textarea");
      comment.className = "admin-news-comment";
      comment.maxLength = 1000;
      comment.placeholder = "Комментарий автору (необязательно)";
      card.appendChild(comment);
      ["approved", "revision", "rejected"].forEach((status) => {
        const action = document.createElement("button");
        action.className = "text-button";
        action.type = "button";
        action.dataset.moderateNews = status;
        action.dataset.submissionId = String(submission.id);
        action.textContent = {
          approved: "Одобрить и опубликовать",
          revision: "Вернуть на доработку",
          rejected: "Отклонить",
        }[status];
        card.appendChild(action);
      });
      container.appendChild(card);
    });
  }

  function renderAdminUsers(users) {
    const container = $("admin-users-list");
    container.replaceChildren();
    if (!users.length) {
      const empty = document.createElement("p");
      empty.className = "admin-config-note";
      empty.textContent = "Пользователи не найдены.";
      container.appendChild(empty);
      return;
    }
    const planNames = {
      free: "Free",
      premium: "Premium",
      pro: "Premium",
      legacy: "Premium",
    };
    users.forEach((user) => {
      const row = document.createElement("div");
      row.className = "admin-report";
      const heading = document.createElement("strong");
      heading.textContent = `Telegram ID ${user.user_id}${
        user.is_admin ? " · администратор" : ""
      }`;
      const status = document.createElement("p");
      const directions = user.directions.length
        ? user.directions.map((type) => type === "taxi" ? "Такси" : "Доставка").join(", ")
        : "Направление не выбрано";
      status.textContent = [
        user.is_active ? "Активен" : "Отключён",
        directions,
        planNames[user.plan_id] || "Неизвестный тариф",
      ].join(" · ");
      const dates = document.createElement("p");
      dates.textContent = `Регистрация: ${user.joined_at || "—"} · Последняя активность: ${user.last_seen_at || "—"}`;
      row.append(heading, status, dates);
      if (!user.is_admin) {
        const actionForm = document.createElement("form");
        actionForm.className = "admin-user-action";
        actionForm.dataset.adminUserStatus = "true";
        actionForm.dataset.userId = String(user.user_id);
        actionForm.dataset.isActive = String(!user.is_active);
        const reasonLabel = document.createElement("label");
        reasonLabel.textContent = "Причина";
        const reason = document.createElement("input");
        reason.name = "reason";
        reason.maxLength = 500;
        reason.required = true;
        reasonLabel.appendChild(reason);
        const action = document.createElement("button");
        action.className = "text-button";
        action.type = "submit";
        action.textContent = user.is_active
          ? "Ограничить доступ"
          : "Возобновить доступ";
        actionForm.append(reasonLabel, action);
        row.appendChild(actionForm);
      }
      container.appendChild(row);
    });
  }

  function renderLaunchDays(days) {
    const card = $("launch-card");
    card.hidden = !days?.length;
    if (card.hidden) return;
    const buttons = [...$("launch-switch").querySelectorAll("button")];
    function select(index) {
      const day = days[index];
      buttons.forEach((button, pos) => button.setAttribute("aria-pressed", String(pos === index)));
      $("launch-count").textContent = day.recorded + " из 100 с первой записью";
      $("launch-progress").value = Math.min(100, day.recorded);
      const metrics = $("launch-metrics");
      metrics.replaceChildren();
      for (const [label, count] of [["Новые аккаунты", day.joined], ["Есть профиль", day.profiles_now],
        ["Заказ или смена", day.recorded], ["Оплатили", day.paid]]) {
        const cell = document.createElement("div");
        const number = document.createElement("strong");
        number.textContent = String(count);
        cell.append(number, label);
        metrics.append(cell);
      }
      $("launch-note").textContent = day.date + " · " + (day.rate_percent == null
        ? "Пока нет новых аккаунтов." : "Дошли до записи: " + day.rate_percent.toLocaleString("ru-RU") + "%.")
        + (day.tracking_complete ? "" : " Сбор событий за день неполный.");
    }
    buttons.forEach((button, index) => {
      button.disabled = !days[index];
      button.onclick = () => select(index);
    });
    select(days[1] && buttons[1].getAttribute("aria-pressed") === "true" ? 1 : 0);
  }

  function renderAdminPanel(
    summary,
    reports,
    partnerOverview,
    partnerRegister,
    gamification,
    news,
    users,
  ) {
    renderLaunchDays(summary.launch_days);
    const formatRetention = (metric) => (
      metric && metric.rate_percent !== null && metric.rate_percent !== undefined
        ? `${metric.rate_percent}% · ${metric.retained_users}/${metric.cohort_users}`
        : "нет зрелой выборки"
    );
    const metrics = [
      ["Пользователи", summary.total_users],
      ["DAU", summary.dau],
      ["WAU" + (summary.tracking_coverage?.wau_complete ? "" : " · неполный период"), summary.wau],
      ["MAU" + (summary.tracking_coverage?.mau_complete ? "" : " · неполный период"), summary.mau],
      ["Полезные действия в 3 дня за неделю" +
        (summary.tracking_coverage?.useful_7d_complete ? "" : " · неполный период"), summary.active_3_days_7d],
      ["Новые за неделю", summary.new_wau],
      ["Вернувшиеся за неделю", summary.returning_wau],
      ["Активация за 24 часа", summary.activation_24h?.eligible
        ? `${summary.activation_24h.rate_percent}% · ${summary.activation_24h.activated}/${summary.activation_24h.eligible}`
        : "нет зрелой выборки"],
      ["1 000 WAU четыре недели подряд", summary.goal_1000_wau_four_weeks == null
        ? "трекинг охватывает меньше четырёх недель" : summary.goal_1000_wau_four_weeks ? "достигнуто" : "ещё нет"],
      ["Исключено тестовых и админских аккаунтов", summary.excluded_test_admin_count],
      ["Удержание D7", formatRetention(summary.retention && summary.retention.day_7)],
      ["Удержание D30", formatRetention(summary.retention && summary.retention.day_30)],
      ["Такси", summary.taxi_profiles],
      ["Доставка", summary.courier_profiles],
      ["Оба направления", summary.both_direction_users],
      ["Смены", summary.work_shifts],
      ["Активные сообщения", summary.active_reports],
      ["Подписки и trial", summary.active_subscriptions],
    ];
    const metricsContainer = $("admin-metrics");
    metricsContainer.replaceChildren();
    metrics.forEach(([label, value]) => {
      const card = document.createElement("div");
      card.className = "admin-metric";
      const title = document.createElement("span");
      title.textContent = label;
      const amount = document.createElement("strong");
      amount.textContent = String(value || 0);
      card.append(title, amount);
      metricsContainer.appendChild(card);
    });
    const sources = $("admin-data-sources");
    sources.replaceChildren();
    (summary.data_sources || []).forEach((source) => {
      const card = document.createElement("div");
      card.className = "admin-source-card";
      const heading = document.createElement("div");
      heading.className = "admin-source-heading";
      const title = document.createElement("strong");
      title.textContent = source.name;
      const status = document.createElement("span");
      status.textContent = source.status;
      const details = document.createElement("p");
      details.textContent = source.details;
      heading.append(title, status);
      card.append(heading, details);
      sources.appendChild(card);
    });
    renderPartnerManagement(partnerOverview);
    renderAdminNews(news);
    renderAdminUsers(users);

    const quality = $("admin-forecast-quality");
    quality.replaceChildren();
    const metricLabels = {
      taxi: "Такси · средняя ошибка коэффициента",
      net_income_per_hour: "Доставка · средняя ошибка дохода/ч",
      orders_per_hour: "Доставка · средняя ошибка заказов/ч",
    };
    Object.entries(summary.forecast_quality || {}).forEach(([type, data]) => {
      const metrics = type === "courier" && Object.keys(data.metrics || {}).length
        ? Object.values(data.metrics)
        : [data];
      metrics.forEach((metric) => {
        const row = document.createElement("div");
        row.className = "admin-quality-row";
        const title = document.createElement("span");
        title.textContent = metricLabels[metric.metric] || metricLabels[type] || type;
        const result = document.createElement("strong");
        const error = metric.mean_absolute_error === null
          ? "пока нет проверенных прогнозов"
          : type === "taxi"
            ? `${metric.mean_absolute_error.toFixed(2)}x`
            : metric.metric === "orders_per_hour"
              ? `${metric.mean_absolute_error.toFixed(2)} заказов/ч`
            : `${currency.format(metric.mean_absolute_error)}/ч`;
        result.textContent = `${error} · ${metric.evaluated || 0} оценено`;
        row.append(title, result);
        quality.appendChild(row);
      });
    });

    const trend = summary.forecast_quality_trend || {};
    const formatTrendError = (value, type, metric) => type === "taxi"
      ? `${value.toFixed(2)}x`
      : metric === "orders_per_hour"
        ? `${value.toFixed(2)} заказов/ч`
        : `${currency.format(value)}/ч`;
    [
      ["taxi", "Такси"],
      ["courier", "Доставка"],
    ].forEach(([type, label]) => {
      Object.entries(trend[type] || {}).forEach(([metric, item]) => {
        const row = document.createElement("div");
        row.className = "admin-quality-row";
        const title = document.createElement("span");
        const windowDays = trend.window_days || 30;
        title.textContent = `${metricLabels[metric] || label} · тренд за ${windowDays} дней`;
        const result = document.createElement("strong");
        if (!item || typeof item !== "object") {
          result.textContent = `нет проверенных прогнозов за ${2 * windowDays} дней`;
          row.append(title, result);
          quality.appendChild(row);
          return;
        }
        const recent = typeof item.recent_mean_absolute_error === "number"
          ? item.recent_mean_absolute_error
          : null;
        const previous = typeof item.previous_mean_absolute_error === "number"
          ? item.previous_mean_absolute_error
          : null;
        if (recent !== null && previous !== null) {
          const change = item.change_percent;
          const changeLabel = change === null
            ? "базовая ошибка 0, сравнение в % недоступно"
            : change === 0
              ? "без изменения"
              : change > 0
                ? `ошибка выросла на ${change}%`
                : `ошибка снизилась на ${Math.abs(change)}%`;
          result.textContent = `${formatTrendError(recent, type, metric)} vs ${formatTrendError(previous, type, metric)} · ${changeLabel} · выборка ${item.recent_evaluated}/${item.previous_evaluated}`;
        } else if (recent !== null) {
          result.textContent = `последние ${trend.window_days || 30} дней: ${formatTrendError(recent, type, metric)}; нет предыдущей выборки · выборка ${item.recent_evaluated}/0`;
        } else {
          result.textContent = item.previous_evaluated
            ? `нет проверенных прогнозов за последние ${trend.window_days || 30} дней; в предыдущем периоде: ${item.previous_evaluated}`
            : `нет проверенных прогнозов за ${2 * (trend.window_days || 30)} дней`;
        }

        row.append(title, result);
        quality.appendChild(row);
      });
    });

    const coverage = summary.district_coverage || {};
    const worst = summary.forecast_quality_by_district || {};
    ["taxi", "courier"].forEach((type) => {
      const label = type === "taxi" ? "Такси" : "Доставка";
      const cover = coverage[type];
      if (cover) {
        const row = document.createElement("div");
        row.className = "admin-quality-row";
        const title = document.createElement("span");
        title.textContent = `${label} · покрытие районов`;
        const value = document.createElement("strong");
        value.textContent = `${cover.covered} из ${cover.total} (${cover.share}%)`;
        row.append(title, value);
        quality.appendChild(row);
        const missing = cover.districts_without_recent_data || [];
        if (missing.length) {
          const details = document.createElement("details");
          details.className = "admin-quality-districts";
          const summary = document.createElement("summary");
          const days = type === "taxi" ? 30 : 90;
          summary.textContent = `${label} · нет новых данных за ${days} дней: ${missing.length} районов`;
          const list = document.createElement("p");
          list.className = "admin-quality-line";
          list.textContent = missing.join(", ");
          details.append(summary, list);
          quality.appendChild(details);
        }
      }
    });
    [
      ["taxi", "taxi", "Такси"],
      ["courier", "courier", "Доставка · по доходу/ч"],
      ["courier_orders_per_hour", "courier", "Доставка · по заказам/ч"],
    ].forEach(([key, type, label]) => {
      const rows = worst[key] || [];
      if (!rows.length) return;
      const block = document.createElement("div");
      block.className = "admin-quality-districts";
      const heading = document.createElement("p");
      heading.className = "eyebrow admin-reports-label";
      heading.textContent = `${label.toUpperCase()} · ГДЕ ОШИБАЕМСЯ СИЛЬНЕЕ`;
      block.appendChild(heading);
      rows.slice(0, 5).forEach((item) => {
        const line = document.createElement("p");
        line.className = "admin-quality-line";
        const error = type === "taxi"
          ? `${item.mean_absolute_error}x`
          : key === "courier_orders_per_hour"
            ? `${item.mean_absolute_error} заказов/ч`
          : `${currency.format(item.mean_absolute_error)}/ч`;
        line.textContent = `${item.district} — ${error} · ${item.evaluated} проверок`;
        block.appendChild(line);
      });
      quality.appendChild(block);
    });

    const reportsContainer = $("admin-reports");
    reportsContainer.replaceChildren();
    if (!reports.length) {
      const empty = document.createElement("p");
      empty.className = "empty-note";
      empty.textContent = "Нет актуальных сообщений для модерации.";
      reportsContainer.appendChild(empty);
    }
    reports.forEach((report) => {
      const card = document.createElement("article");
      card.className = "admin-report";
      const heading = document.createElement("strong");
      heading.textContent = `${report.work_type === "taxi" ? "Такси" : "Доставка"} · ${reportCategoryLabels[report.category] || report.category}`;
      const meta = document.createElement("p");
      meta.className = "admin-report-meta";
      meta.textContent = `${report.district} · Telegram ID ${report.user_id} · ${formatCoefficientTime(report.created_at)} · ${report.status}`;
      const details = document.createElement("p");
      details.className = "driver-report-details";
      details.textContent = report.details || "Без заметки";
      const action = document.createElement("button");
      action.className = "text-button";
      action.type = "button";
      action.dataset.moderateReport = "true";
      action.dataset.reportId = String(report.id);
      action.dataset.status = report.status === "active" ? "hidden" : "active";
      action.textContent = report.status === "active" ? "Скрыть сообщение" : "Восстановить";
      card.append(heading, meta, details, action);
      reportsContainer.appendChild(card);
    });

    const rulesContainer = $("admin-partner-rules");
    rulesContainer.replaceChildren(
      createPartnerRewardRuleForm(null),
      ...(partnerOverview.reward_rules || []).map(createPartnerRewardRuleForm),
    );

    const reviewContainer = $("admin-partner-review");
    reviewContainer.replaceChildren();
    const reviewItems = partnerOverview.manual_review || [];
    if (!reviewItems.length) {
      const empty = document.createElement("p");
      empty.className = "empty-note";
      empty.textContent = "Нет начислений в очереди проверки.";
      reviewContainer.appendChild(empty);
    }
    reviewItems.forEach((item) => {
      const card = document.createElement("article");
      card.className = "admin-report";
      const heading = document.createElement("strong");
      heading.textContent = `Начисление · ${item.payment_ref}`;
      const meta = document.createElement("p");
      meta.className = "admin-report-meta";
      meta.textContent = `Партнёр Telegram ID ${item.ambassador_user_id} · клиент ${item.user_id} · ${item.city || "город не указан"} · ${item.status} · ${new Date(item.created_at * 1000).toLocaleString("ru-RU")}`;
      const apply = document.createElement("button");
      apply.className = "text-button";
      apply.type = "button";
      apply.dataset.reprocessAccrual = "true";
      apply.dataset.paymentRef = item.payment_ref;
      apply.textContent = "Применить активное правило";
      card.append(heading, meta, apply);
      reviewContainer.appendChild(card);
    });

    const accrualsContainer = $("admin-partner-accruals");
    accrualsContainer.replaceChildren();
    const accruals = partnerOverview.correctable_accruals || [];
    if (!accruals.length) {
      const empty = document.createElement("p");
      empty.className = "empty-note";
      empty.textContent = "Нет невыплаченных начислений для корректировки.";
      accrualsContainer.appendChild(empty);
    }
    accruals.forEach((accrual) => {
      const card = document.createElement("article");
      card.className = "admin-report";
      const heading = document.createElement("strong");
      heading.textContent = `Начисление · ${accrual.payment_ref}`;
      const meta = document.createElement("p");
      meta.className = "admin-report-meta";
      meta.textContent = `Партнёр Telegram ID ${accrual.ambassador_user_id} · клиент ${accrual.user_id} · ${accrual.city || "город не указан"} · ${currency.format(accrual.reward_kopeks / 100)} · ${new Date(accrual.created_at * 1000).toLocaleString("ru-RU")}`;
      const form = document.createElement("form");
      form.className = "admin-accrual-correction";
      form.dataset.paymentRef = accrual.payment_ref;
      form.dataset.oldReward = String(accrual.reward_kopeks);
      const amountLabel = document.createElement("label");
      amountLabel.className = "admin-config-field";
      amountLabel.textContent = "Новое начисление, ₽";
      const amount = document.createElement("input");
      amount.type = "number";
      amount.name = "reward_rubles";
      amount.min = "0";
      amount.max = "21474836.47";
      amount.step = "0.01";
      amount.required = true;
      amount.value = (accrual.reward_kopeks / 100).toFixed(2);
      amountLabel.appendChild(amount);
      const reasonLabel = document.createElement("label");
      reasonLabel.className = "admin-config-field";
      reasonLabel.textContent = "Причина корректировки";
      const reason = document.createElement("input");
      reason.type = "text";
      reason.name = "reason";
      reason.maxLength = 500;
      reason.required = true;
      reasonLabel.appendChild(reason);
      const save = document.createElement("button");
      save.className = "text-button";
      save.type = "submit";
      save.textContent = "Сохранить корректировку";
      form.append(amountLabel, reasonLabel, save);
      card.append(heading, meta, form);
      accrualsContainer.appendChild(card);
    });

    const payoutsContainer = $("admin-partner-payouts");
    payoutsContainer.replaceChildren();
    const payouts = [...(partnerOverview.payouts || [])].sort((a, b) => {
      const activeDifference = Number(b.status === "processing")
        - Number(a.status === "processing");
      return activeDifference || b.created_at - a.created_at;
    });
    const payoutStatuses = {
      processing: "ожидает решения",
      paid: "оплачено вручную",
      rejected: "отклонено",
    };
    if (!payouts.length) {
      const empty = document.createElement("p");
      empty.className = "empty-note";
      empty.textContent = "Пока нет запросов на выплату.";
      payoutsContainer.appendChild(empty);
    }
    payouts.forEach((payout) => {
      const card = document.createElement("article");
      card.className = "admin-report";
      const heading = document.createElement("strong");
      heading.textContent = `Запрос №${payout.id} · ${currency.format(payout.amount_kopeks / 100)}`;
      const meta = document.createElement("p");
      meta.className = "admin-report-meta";
      meta.textContent = `Партнёр Telegram ID ${payout.ambassador_user_id} · ${new Date(payout.created_at * 1000).toLocaleString("ru-RU")} · ${payoutStatuses[payout.status] || payout.status}`;
      card.append(heading, meta);
      if (payout.status === "processing") {
        ["paid", "rejected"].forEach((status) => {
          const action = document.createElement("button");
          action.className = "text-button";
          action.type = "button";
          action.dataset.resolvePayout = "true";
          action.dataset.payoutId = String(payout.id);
          action.dataset.status = status;
          action.textContent = status === "paid"
            ? "Подтвердить оплату"
            : "Отклонить и вернуть баланс";
          card.appendChild(action);
        });
      }
      payoutsContainer.appendChild(card);
    });
    renderPartnerRegister(partnerRegister);
    renderAdminGamification(gamification);
    $("admin-panel").hidden = false;
    updateProfilePrivileges();
  }

  const shell = document.querySelector(".app-shell");
  const mainViews = new Set(["overview", "districts", "diary", "profile"]);
  const protectedViews = { partner: "partner-profile-card", admin: "admin-panel" };
  let sections = {};
  let sectionRequest = 0;

  async function openPrivateSection(view) {
    const number = ++sectionRequest;
    const panel = $(protectedViews[view]);
    const status = $(view + "-loading");
    const retry = $(view + "-retry");
    retry.hidden = panel.hidden = true;
    status.textContent = "Обновляем данные…";
    try {
      if (view === "admin") await loadAdminPanel(number);
      else await loadPartnerProfile(number);
      if (number !== sectionRequest) return;
      status.textContent = panel.hidden ? "Доступ к разделу закрыт." : "";
    } catch (error) {
      if (number !== sectionRequest) return;
      panel.hidden = true;
      status.textContent = "Не удалось загрузить раздел.";
      retry.hidden = false;
      showError(error);
    }
  }
  for (const view of Object.keys(protectedViews)) {
    $(view + "-retry").addEventListener("click", () => openPrivateSection(view));
  }
  const pageHistory = ["overview"];
  let restoringHistoryDepth = null;
  const dirtyForms = new Set();
  let subscriptionTrigger = null;

  function confirmLeave() {
    const current = $(`view-${shell.dataset.activeView}`);
    const changed = [...dirtyForms].filter((form) =>
      current.contains(form) || [...form.elements].some((field) => current.contains(field)),
    );
    if (!changed.length) return true;
    if (!window.confirm("Выйти со страницы? Несохранённые изменения могут быть потеряны.")) {
      return false;
    }
    changed.forEach((form) => dirtyForms.delete(form));
    return true;
  }

  function updateBackButton() {
    const canGoBack = !mainViews.has(shell.dataset.activeView) || !$("subscription-screen").hidden;
    $("page-back").hidden = mainViews.has(shell.dataset.activeView);
    if (canGoBack) tg?.BackButton?.show();
    else tg?.BackButton?.hide();
  }

  function openSubscriptionDialog() {
    const screen = $("subscription-screen");
    if (screen.hidden) subscriptionTrigger = document.activeElement;
    screen.hidden = false;
    shell.inert = true;
    $("subscription-close").focus();
    updateBackButton();
  }

  function closeSubscriptionDialog() {
    if (subscriptionPaymentSubmitting) return;
    cancelSubscriptionPromoCheck();
    $("subscription-screen").hidden = true;
    shell.inert = false;
    subscriptionTrigger?.focus();
    subscriptionTrigger = null;
    updateBackButton();
  }

  function updateProfilePrivileges() {
    for (const [view, id] of Object.entries(protectedViews)) {
      if (!sections[view]) $(id).hidden = true;
      document.querySelector(`#profile-privileged [data-open-view="${view}"]`).hidden = !sections[view];
    }
    $("profile-privileged").hidden = Object.keys(protectedViews).every((view) => !sections[view]);
  }

  function renderFinanceTab() {
    document.querySelectorAll("[data-finance-tab]").forEach((button) => {
      const active = button.dataset.financeTab === financeTab;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
    });
    document.querySelectorAll("[data-finance-panel]").forEach((panel) => {
      panel.hidden = panel.dataset.financePanel !== financeTab;
    });
  }

  function renderView(view) {
    if (view !== "overview") $("offer-calculator").open = false;
    const page = $(`view-${view}`);
    ++sectionRequest;
    shell.dataset.activeView = view;
    shell.classList.toggle("subnav", !mainViews.has(view));
    document.querySelectorAll(".view").forEach((section) => {
      section.classList.toggle("active", section === page);
    });
    $("header-brand").hidden = view !== "overview";
    $("page-title").textContent = page.dataset.title;
    $("page-title").hidden = view === "overview";
    $("role-control").hidden = !mainViews.has(view);
    $("role-options").hidden = true;
    $("role-control").setAttribute("aria-expanded", "false");
    document.querySelectorAll(".nav-button").forEach((button) => {
      const active = button.dataset.view === page.dataset.owner;
      button.classList.toggle("active", active);
      if (active) button.setAttribute("aria-current", "page");
      else button.removeAttribute("aria-current");
    });
    updateBackButton();
    const swipeMethod = view === "districts" ? tg?.disableVerticalSwipes : tg?.enableVerticalSwipes;
    if (typeof swipeMethod === "function") swipeMethod.call(tg);
    if (view === "overview" || view === "diary") {
      const mount = view === "overview" ? "overview-shift-mount" : "finance-shift-mount";
      $(mount).append($("active-shift-card"));
    }
    if (view === "districts") {
      window.requestAnimationFrame(() => {
        renderCoefficientMap(districtGroups, true);
        window.setTimeout(fitCoefficientMapToViewport, 250);
      });
      if (hasTelegramAuth) {
        Promise.all([refreshMarketStats(), loadDriverReports()]).catch(showError);
      }
    }
    if (view === "orderlist" || view === "diary") {
      const owner = view === "orderlist" ? $("orderlist-mount") : $("finance-orders");
      owner.append($("orders-card"));
      if (view === "orderlist" || financeTab === "orders") loadScreenshotOrders();
    }
    if (protectedViews[view]) openPrivateSection(view);
    if (view === "privacy") renderPrivacyConsents().catch(showError);
    if (view === "order") refreshOcrEntry();
    if (view === "news") loadNews().catch(showError);
    if (view === "support") renderSupportRequests().catch(showError);
    if (view === "shiftplanner") loadShiftPlanner(plannerDay, true);
    if (view === "overview") {
      loadShiftPlanner();
      loadOverviewInsights();
      if ($("active-shift-card").hidden) loadActiveShift().catch(showError);
    }
    if (view === "gamification") {
      loadOverviewInsights();
      loadGamification().catch(showError);
    }
    if (["overview", "gamification", "profile"].includes(view)) {
      loadRewards();
      loadJourney();
    }
    if (view === "goals") loadDiaryGoals().catch(showError);
    window.scrollTo({ top: 0, behavior: "instant" });
    if (view !== "overview") $("page-title").focus({ preventScroll: true });
  }

  function setView(view) {
    if (!$(`view-${view}`)) return false;
    if (view === shell.dataset.activeView) return true;
    if (protectedViews[view] && !sections[view]) return false;
    if (view === "districts" && !hasPlanFeature("map")) {
      if (!hasTelegramAuth) {
        showError({ status: 401 });
        return false;
      }
      showSubscriptionScreen(currentSubscription);
      return false;
    }
    if (!confirmLeave()) return false;
    pageHistory.push(view);
    window.history.pushState({ moventaView: view, depth: pageHistory.length }, "");
    renderView(view);
    return true;
  }

  function goBack() {
    if ($("district-sheet").open) return $("district-sheet").close();
    if (!$("subscription-screen").hidden) return closeSubscriptionDialog();
    if (pageHistory.length > 1) window.history.back();
  }

  window.history.replaceState({ moventaView: "overview", depth: 1 }, "");
  window.addEventListener("popstate", (event) => {
    const depth = event.state?.depth;
    const view = event.state?.moventaView;
    if (restoringHistoryDepth !== null) {
      if (depth === restoringHistoryDepth) restoringHistoryDepth = null;
      return;
    }
    if (!depth || !$(`view-${view}`)) return;
    if (!$("subscription-screen").hidden) closeSubscriptionDialog();
    if (!confirmLeave()) {
      const delta = pageHistory.length - depth;
      if (delta) {
        restoringHistoryDepth = pageHistory.length;
        window.history.go(delta);
      }
      return;
    }
    const allowed = !(protectedViews[view] && !sections[view])
      && (view !== "districts" || hasPlanFeature("map"));
    pageHistory.length = depth;
    pageHistory[depth - 1] = allowed ? view : "overview";
    renderView(pageHistory[depth - 1]);
  });
  document.addEventListener("input", (event) => {
    const form = event.target.form;
    if (form?.closest(".view") && form.id !== "offer-form") dirtyForms.add(form);
  });
  $("page-back").addEventListener("click", goBack);
  tg?.BackButton?.onClick(goBack);
  $("subscription-close").addEventListener("click", closeSubscriptionDialog);
  $("subscription-screen").addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeSubscriptionDialog();
    if (event.key !== "Tab") return;
    const controls = [...event.currentTarget.querySelectorAll("button, input, a, summary")]
      .filter((element) => !element.disabled && element.getClientRects().length);
    const first = controls[0];
    const last = controls.at(-1);
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last?.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first?.focus();
    }
  });
  $("role-control").addEventListener("click", () => {
    if (availableWorkTypes.length < 2) {
      setView("transport");
      return;
    }
    const options = $("role-options");
    options.hidden = !options.hidden;
    $("role-control").setAttribute("aria-expanded", String(!options.hidden));
  });
  async function refreshOcrEntry() {
    const status = $("order-ocr-status");
    // Opening the bot chat is navigation, not consent to send a screenshot.
    $("order-open-chat").disabled = false;
    status.textContent = "Проверяем доступность OCR в чате…";
    try {
      const { ocr } = await (await api("/api/privacy/consents")).json();
      if (!ocr.version) status.textContent = "OCR в чате доступен в тестовом режиме. Адрес получателя и полный текст не сохраняются.";
      else if (!ocr.accepted) status.textContent = "Для распознавания в чате нужно согласие. Ручной ввод доступен.";
      else status.textContent = "Распознавание доступно в чате с ботом.";
    } catch (error) {
      status.textContent = "Не удалось проверить OCR в чате. Используй ручной ввод.";
    }
  }

  function openMoventaChat() {
    const botLink = "https://t.me/taxi_forecast_msk_bot";
    try {
      if (typeof tg?.openTelegramLink === "function") { tg.openTelegramLink(botLink); return; }
    } catch (error) { /* older WebView fallback */ }
    try {
      if (hasTelegramAuth && typeof tg?.close === "function") { tg.close(); return; }
    } catch (error) { /* external browser fallback */ }
    window.location.assign(botLink);
  }
  $("order-open-chat").addEventListener("click", openMoventaChat);

  function fitCoefficientMapToViewport() {
    if (
      coefficientMap
      && document.querySelector("#view-districts").classList.contains("active")
    ) {
      coefficientMap.container.fitToViewport();
    }
  }

  function fitCoefficientMapToViewportIfResized() {
    const { width, height } = mapContainer.getBoundingClientRect();
    if (!width || !height) return;
    const size = `${Math.round(width)}x${Math.round(height)}`;
    if (size === coefficientMapViewportSize) return;
    coefficientMapViewportSize = size;
    fitCoefficientMapToViewport();
  }

  const mapContainer = $("coefficient-map");
  function restoreCoefficientMapGestures() {
    if (coefficientMap) {
      coefficientMap.behaviors.enable(["drag", "multiTouch"]);
    }
  }
  ["touchstart", "touchend", "touchcancel", "pointerdown", "pointerup", "pointercancel"]
    .forEach((eventName) => {
      mapContainer.addEventListener(eventName, restoreCoefficientMapGestures, {
        capture: true,
        passive: true,
      });
    });
  if (typeof ResizeObserver !== "undefined") {
    const mapResizeObserver = new ResizeObserver(fitCoefficientMapToViewportIfResized);
    mapResizeObserver.observe(mapContainer);
  }
  window.addEventListener("resize", fitCoefficientMapToViewportIfResized);

  function updateWorkTypeButtons() {
    $("shift-start-field").hidden = workType !== "courier";
    const coefficientInput = $("coefficient");
    const courierCoefficient = workType === "courier";
    $("coefficient-label").textContent = courierCoefficient
      ? "Надбавка за спрос"
      : "Коэффициент";
    $("coefficient-unit").textContent = courierCoefficient ? "%" : "x";
    $("coefficient-hint").textContent = courierCoefficient
      ? "Укажи только надбавку за спрос, без рейтинга. Если разбивка неизвестна, пропусти замер."
      : "Например, 1.8x";
    coefficientInput.min = courierCoefficient ? "0" : "0.5";
    coefficientInput.max = courierCoefficient ? "400" : "5";
    coefficientInput.step = courierCoefficient ? "1" : "0.1";
    coefficientInput.inputMode = courierCoefficient ? "numeric" : "decimal";
    coefficientInput.placeholder = courierCoefficient ? "80" : "1.8";
    document.querySelectorAll("[data-work-type]").forEach((button) => {
      button.hidden = !availableWorkTypes.includes(button.dataset.workType);
      button.classList.toggle("active", button.dataset.workType === workType);
    });
    const roleLabel = workType === "courier" ? "Курьер" : "Таксист";
    $("role-label").textContent = roleLabel;
    const mapLink = $("view-overview").querySelector('.overview-quick[data-open-view="districts"] small');
    mapLink.textContent = hasPlanFeature("map") ? "Районы Москвы" : "Premium";
    $("profile-role-copy").textContent = `${roleLabel} · Telegram`;
    const roleIcon = document.querySelector(`[data-work-type="${workType}"] .icon`);
    $("role-control").querySelector(".icon").replaceWith(roleIcon.cloneNode(true));
    const typeSelect = $("profile-work-type");
    const labels = { taxi: "Такси", courier: "Курьерская доставка" };
    typeSelect.replaceChildren(
      ...availableWorkTypes.map((type) => new Option(labels[type], type)),
    );
    typeSelect.value = workType;
    $("base-bonus-level").closest(".field").hidden = workType !== "courier";
    const directionsList = $("profile-directions-list");
    directionsList.replaceChildren();
    availableWorkTypes.forEach((type) => {
      const direction = document.createElement("span");
      direction.className = "profile-direction-chip";
      direction.textContent = labels[type];
      directionsList.appendChild(direction);
    });
    const addDirectionButton = $("add-direction-button");
    const missingType = availableWorkTypes.includes("taxi") ? "courier" : "taxi";
    addDirectionButton.hidden = availableWorkTypes.length >= 2;
    addDirectionButton.textContent = `Добавить ${labels[missingType].toLocaleLowerCase("ru")}`;
  }

  let switchingWorkType = false;
  async function setWorkType(value) {
    $("role-options").hidden = true;
    $("role-control").setAttribute("aria-expanded", "false");
    if (switchingWorkType || value === workType || !availableWorkTypes.includes(value)) return;
    if (!confirmLeave()) {
      $("profile-work-type").value = workType;
      return;
    }
    switchingWorkType = true;
    $("role-control").disabled = true;
    $("profile-work-type").disabled = true;
    try {
      await api("/api/profile/active", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ work_type: value }),
      });
      workType = value;
      ++marketRequest;
      ++reportsRequest;
      ++ordersRequest;
      showMissingPickup = false;
      reviewOrders = false;
      $("pulse-pick").textContent = "Выбрать район";
      $("map-manual-district").value = "";
      schemeInitialized = false;
      schemeZoom = 2.5;
      $("coefficient").value = "";
      clearEstimate();
      $("shift-district").value = "";
      $("delivered-district").value = "";
      $("diary-goals").replaceChildren();
      $("courier-shift-insights").hidden = true;
      $("active-shift-card").hidden = true;
      $("shift-message").textContent = "";
      $("weekly-goal-progress").style.width = "0%";
      $("weekly-goal-caption").textContent = "";
      $("weekly-goal-title").textContent = "—";
      for (const id of ["week-chart", "weekday-efficiency", "expense-breakdown"]) $(id).replaceChildren();
      for (const id of ["period-comparison", "gross-income", "screenshot-order-income", "total-expenses",
        "hours-worked", "economic-profit", "expenses-per-km", "average-check", "average-order-duration"]) {
        $(id).textContent = "—";
        $(id).removeAttribute("title");
      }
      $("active-shift-message").textContent = "";
      for (const id of ["courier-ocr-observations", "courier-ocr-order-stats", "map-courier-observations"]) {
        renderCourierOcrObservations(id, []);
      }
      renderDriverReports([]);
      renderDistricts([], null);
      renderRecommendations(null);
      if (hasPlanFeature("map")) {
        $("recommendations").replaceChildren();
        $("forecast-note").textContent = "Загружаем прогноз для выбранной роли…";
        $("forecast-title").textContent = "Прогноз по районам";
      }
      activeShift = null;
      $("shift-form").reset();
      setWorkDate();
      resetShiftEditMode();
      updateShiftPreview();
      prepareOrderEditor("manual");
      lastOverview = null;
      overviewFailed = false;
      renderWeeklyDiary();
      $("my-week-metrics").replaceChildren();
      $("my-week-note").textContent = "Загружаем ставки и смены для выбранной роли…";
      renderMyShift();
      updateWorkTypeButtons();
      plannerDay = "today";
      $("courier-planner-card").hidden = true;
      $("planner-results").hidden = true;
      ++plannerRequest;
      if (shell.dataset.activeView === "shiftplanner") loadShiftPlanner("today", true);
      const results = await Promise.allSettled([
        loadDashboard(),
        ...(financeTab === "orders" || shell.dataset.activeView === "orderlist"
          ? [loadScreenshotOrders()] : []),
        loadProfile(value),
        loadDiaryGoals(),
        loadActiveShift(),
        loadOverviewInsights(),
        loadJourney(),
      ]);
      const failed = results.find((result) => result.status === "rejected");
      if (failed) throw failed.reason;
      return true;
    } catch (error) {
      $("profile-work-type").value = workType;
      showError(error);
    } finally {
      switchingWorkType = false;
      $("role-control").disabled = false;
      $("profile-work-type").disabled = false;
    }
  }

  function setPeriod(value) {
    if (period !== value) reviewOrders = false;
    period = value;
    document.querySelectorAll(".period-button").forEach((button) => {
      const active = button.dataset.period === value;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
    });
    if (hasTelegramAuth) loadDashboard().catch(showError);
    if (financeTab === "orders" || shell.dataset.activeView === "orderlist") loadScreenshotOrders();
  }

  let sheetDistrict = "";
  function openDistrictSheet(district, details) {
    sheetDistrict = district;
    $("pulse-source").textContent = (workType === "taxi" ? "Такси" : "Доставка")
      + (mapLayer === "forecast" ? " · Прогноз" : " · Наблюдения");
    if (shell.dataset.activeView === "districts") {
      $("pulse-pick").textContent = district;
      $("map-manual-district").value = district;
    }
    if (!scheme.hidden) {
      schemePaths.forEach((path, name) => path.classList.toggle("selected", name === district));
      scheduleLabels();
    }
    $("district-sheet-title").textContent = district;
    $("district-sheet-details").textContent = details;
    if (!$("district-sheet").open) $("district-sheet").showModal();
  }

  $("district-sheet-report").addEventListener("click", () => {
    $("district-sheet").close();
    $("report-district").value = sheetDistrict;
    $("coefficient-district").value = sheetDistrict;
    setView("report");
  });
  $("map-manual-district").addEventListener("change", (event) => {
    const district = event.currentTarget.value;
    if (!district) {
      $("pulse-pick").textContent = "Выбрать район";
      schemePaths.forEach(path => path.classList.remove("selected"));
      scheduleLabels();
      return;
    }
    $("overview-district").textContent = `Москва · ${district}`;
    const item = districtGroups.flatMap(group => group.districts).find(row => row.name === district);
    if (!scheme.hidden && districtCenters[district]) {
      const { lon, lat } = districtCenters[district];
      zoomScheme(Math.max(4, schemeZoom), schemePoint(lon, lat));
      scheme.scrollIntoView({block: "center"});
    }
    openDistrictSheet(district, item ? mapReading(item).details : "Данные о районе пока не загружены.");
  });

  function fillDistrictSelect(select, placeholder, selectedValue = "") {
    select.replaceChildren(new Option(placeholder, ""));
    districtGroups.forEach((group) => {
      const optgroup = document.createElement("optgroup");
      optgroup.label = group.name;
      group.districts.forEach((district) => {
        optgroup.appendChild(new Option(district.name, district.name));
      });
      select.appendChild(optgroup);
    });
    select.value = selectedValue;
  }

  function updateReportForm() {
    const currentDistrict = $("report-district").value;
    fillDistrictSelect($("report-district"), "Выбери район", currentDistrict);
    const categorySelect = $("report-category");
    const currentCategory = categorySelect.value;
    categorySelect.replaceChildren(
      new Option("Выбери событие", ""),
      ...reportCategories[workType].map((category) => new Option(
        reportCategoryLabels[category],
        category,
      )),
    );
    if (reportCategories[workType].includes(currentCategory)) {
      categorySelect.value = currentCategory;
    }
  }

  function renderDriverReports(reports) {
    const container = $("driver-reports");
    container.replaceChildren();
    if (!reports.length) {
      const empty = document.createElement("p");
      empty.className = "empty-note";
      empty.textContent = "Пока нет сообщений по выбранному виду работы. Поделись тем, что видишь.";
      container.appendChild(empty);
      return;
    }

    reports.forEach((report) => {
      const card = document.createElement("article");
      card.className = "driver-report";
      const heading = document.createElement("div");
      heading.className = "driver-report-heading";
      const title = document.createElement("strong");
      title.textContent = reportCategoryLabels[report.category] || "Обстановка";
      const confidence = document.createElement("span");
      confidence.className = `report-confidence ${report.confidence || "single"}`;
      confidence.textContent = report.confidence === "high"
        ? "3+ водителей"
        : report.confidence === "corroborated"
          ? "Подтвердили двое"
          : "Одно сообщение";
      heading.append(title, confidence);
      const note = document.createElement("p");
      note.className = "driver-report-details";
      note.textContent = report.details || "Без дополнительной заметки";
      const meta = document.createElement("span");
      meta.className = "driver-report-meta";
      meta.textContent = `${report.district} · ${formatCoefficientTime(report.created_at)} · до ${formatCoefficientTime(report.expires_at)}`;
      card.append(heading, note, meta);
      container.appendChild(card);
    });
  }

  function renderDistricts(groups, forecast = currentForecast) {
    currentForecast = forecast && forecast.work_type === workType ? forecast : null;
    const forecastByDistrict = forecastDistrictLookup(currentForecast);
    districtGroups = groups.map((group) => ({
      ...group,
      districts: group.districts.map((district) => ({
        ...district,
        forecast: forecastByDistrict.get(district.name) || null,
      })),
    }));
    populateCourierDistrictChoices();
    const container = $("district-groups");
    const openGroups = new Set(
      Array.from(container.querySelectorAll(".district-group[open] .okrug-title"))
        .map((title) => title.textContent),
    );
    container.replaceChildren();

    districtGroups.forEach((group) => {
      const details = document.createElement("details");
      details.className = "district-group";
      details.open = openGroups.has(group.name);

      const summary = document.createElement("summary");
      const title = document.createElement("span");
      title.className = "okrug-title";
      title.textContent = group.name;
      const meta = document.createElement("span");
      meta.className = "okrug-meta";
      meta.textContent = `${group.districts.length} районов`;
      summary.append(title, meta);

      const rows = document.createElement("div");
      rows.className = "district-rows";
      group.districts.forEach((district) => {
        const row = document.createElement("div");
        row.className = "district-row";
        row.dataset.district = district.name;
        const name = document.createElement("button");
        name.type = "button";
        name.className = "district-name";
        name.addEventListener("click", () => openDistrictSheet(district.name, mapReading(district).details));
        name.textContent = district.name;
        const statistic = document.createElement("span");
        statistic.className = "district-stat";
        statistic.textContent = mapLayer === "forecast"
          ? !district.forecast ? "Нет оценки" : isContextForecast(district.forecast)
            ? contextForecastLabel
            : !hasMapForecast(district.forecast, selectedHorizon, workType)
              ? `Нет оценки на ${selectedHorizon} мин`
              : `${scoreFor(district.forecast, selectedHorizon)}/100 · уверенность ${district.forecast.confidence}%`
          : district.records
          ? `${marketReading(district.avg_coefficient)} · ${district.records} зам. · ${formatCoefficientTime(district.last_update)}`
          : district.report_count
            ? `${district.report_count} ${plural(district.report_count, "сообщение", "сообщения", "сообщений")}`
            : "пока без замеров";
        if (mapLayer === "forecast"
          ? hasMapForecast(district.forecast, selectedHorizon, workType) : district.records || district.report_count) {
          statistic.classList.add("has-data");
        }
        row.append(name, statistic);
        rows.appendChild(row);
      });

      details.append(summary, rows);
      container.appendChild(details);
    });
    const empty = document.createElement("p");
    empty.className = "empty-note district-empty";
    empty.textContent = "Не нашёлся район. Попробуй другое название.";
    empty.hidden = true;
    container.appendChild(empty);

    const selectedCoefficientDistrict = $("coefficient-district").value;
    const selectedShiftDistrict = $("shift-district").value;
    fillDistrictSelect(
      $("coefficient-district"),
      "Выбери район",
      selectedCoefficientDistrict,
    );
    fillDistrictSelect(
      $("shift-district"),
      "Не указывать",
      selectedShiftDistrict,
    );
    const manualDistrict = $("map-manual-district");
    fillDistrictSelect(manualDistrict, "Выбрать вручную", manualDistrict.value);
    updateReportForm();
    applyDistrictSearch();
    renderCoefficientMap(districtGroups);
  }

  function populateCourierDistrictChoices() {
    const allDistricts = districtGroups.flatMap((group) =>
      group.districts.map((district) => district.name)
    );
    const watched = $("watched-districts");
    const selectedWatched = new Set(
      Array.from(watched.selectedOptions || []).map((option) => option.value),
    );
    watched.replaceChildren(...allDistricts.map((name) => {
      const option = new Option(name, name);
      option.selected = selectedWatched.has(name) || watchedDistricts.includes(name);
      return option;
    }));
    const delivered = $("delivered-district");
    const selectedDelivery = delivered.value;
    delivered.replaceChildren(
      new Option(workType === "courier" ? "Выбери район доставки" : "Выбери район высадки пассажира", ""),
      ...allDistricts.map((name) => new Option(name, name)),
    );
    delivered.value = selectedDelivery;
  }

  function marketReading(coefficient) {
    return workType === "courier"
      ? "+" + Math.round((coefficient - 1) * 100) + "%"
      : Number(coefficient).toLocaleString("ru-RU", { maximumFractionDigits: 2 }) + "×";
  }

  function coefficientColor(value, hasData) {
    if (!hasData) return "#87939e";
    if (value >= 2.5) return "#d781ff";
    if (value >= 2) return "#ff8176";
    if (value >= 1.6) return "#ffb84c";
    if (value >= 1.3) return "#f3d16b";
    return "#7ce0b1";
  }

  function forecastColor(value, hasData) {
    if (!hasData) return "#87939e";
    if (value >= 80) return "#d781ff";
    if (value >= 60) return "#ff8176";
    if (value >= 40) return "#ffb84c";
    if (value >= 20) return "#f3d16b";
    return "#7ce0b1";
  }

  function updateMapLegend() {
    const legend = $("map-legend");
    const definitions = mapLayer === "forecast"
      ? [
        ["no-data", "Нет прогноза"],
        ["low", "0–19"],
        ["mid-low", "20–39"],
        ["medium", "40–59"],
        ["high", "60–79"],
        ["peak", "80–100"],
        ["community", "есть сообщения"],
      ]
      : workType === "courier" ? [
        ["no-data", "Нет данных"], ["low", "<30%"], ["mid-low", "30–59%"],
        ["medium", "60–99%"], ["high", "100–149%"], ["peak", "от 150%"],
        ["community", "есть сообщения"],
      ] : [
        ["no-data", "Нет данных"],
        ["low", "<1,3x"],
        ["mid-low", "1,3–1,5x"],
        ["medium", "1,6–1,9x"],
        ["high", "2,0–2,4x"],
        ["peak", "от 2,5x"],
        ["community", "есть сообщения"],
      ];
    legend.replaceChildren();
    definitions.forEach(([colorClass, label]) => {
      const item = document.createElement("span");
      const dot = document.createElement("i");
      dot.className = `legend-dot ${colorClass}`;
      item.append(dot, document.createTextNode(label));
      legend.appendChild(item);
    });
  }

  function toYandexCoordinates(geometry) {
    const convertRing = (ring) => ring.map(([longitude, latitude]) => [latitude, longitude]);
    if (geometry.type === "Polygon") {
      return geometry.coordinates.map(convertRing);
    }
    return geometry.coordinates.map((polygon) => polygon.map(convertRing));
  }

  function showMapError(text, retryAction = () => renderCoefficientMap(districtGroups)) {
    $("map-report-count").textContent = "Карта недоступна";
    if (!coefficientMap) mapContainer.hidden = true;
    const message = $("map-message");
    message.classList.add("map-error");
    message.replaceChildren();
    const explanation = document.createElement("span");
    explanation.textContent = text;
    const retry = document.createElement("button");
    retry.className = "map-retry";
    retry.type = "button";
    retry.textContent = "Повторить";
    retry.addEventListener("click", retryAction, { once: true });
    message.append(explanation, retry);
  }

  function loadYandexMaps() {
    if (yandexMapsPromise) return yandexMapsPromise;
    const script = document.createElement("script");
    const url = new URL("https://api-maps.yandex.ru/2.1/");
    url.searchParams.set("apikey", yandexMapsApiKey);
    url.searchParams.set("lang", "ru_RU");
    script.src = url.toString();
    yandexMapsPromise = new Promise((resolve, reject) => {
      const timeoutId = window.setTimeout(() => {
        script.remove();
        reject(new Error("Timed out loading Yandex Maps API"));
      }, 15000);
      const fail = (error) => {
        window.clearTimeout(timeoutId);
        script.remove();
        reject(error);
      };
      script.addEventListener("load", () => {
        if (!window.ymaps) {
          fail(new Error("Yandex Maps API did not initialize"));
          return;
        }
        window.ymaps.ready(() => {
          window.clearTimeout(timeoutId);
          resolve(window.ymaps);
        });
      }, { once: true });
      script.addEventListener(
        "error",
        () => fail(new Error("Could not load Yandex Maps API")),
        { once: true },
      );
      document.head.appendChild(script);
    }).catch((error) => {
      yandexMapsPromise = null;
      throw error;
    });
    return yandexMapsPromise;
  }

  // Only bundled OSM polygons. Both renderers use the same reading.
  let schemeRequested = false;
  let schemeZoom = 2.5;
  let schemeInitialized = false;
  const schemePaths = new Map();
  const scheme = $("pulse-map");
  const viewport = $("pulse-scroll");
  const shapes = $("pulse-shapes");

  function schemePoint(lon, lat) {
    // North up, local equirectangular projection at Moscow's latitude.
    return [500 + (lon - 37.4) * 600, 500 + (55.58 - lat) * 1065];
  }

  // Label only verified interior points. Prefer the selection and measured areas.
  let labelFrame;
  function scheduleLabels() {
    cancelAnimationFrame(labelFrame);
    labelFrame = requestAnimationFrame(() => {
      const layer = $("pulse-labels");
      if (scheme.hidden || !viewport.clientWidth) return;
      const bounds = shapes.getBoundingClientRect();
      const frame = layer.getBoundingClientRect();
      const positions = [];
      for (const path of shapes.children) {
        const name = path.dataset.name;
        const center = districtCenters[name];
        if (!center) continue;
        const [lonX, latY] = schemePoint(center.lon, center.lat);
        const x = lonX / 1000 * bounds.width + bounds.left - frame.left;
        const y = latY / 1000 * bounds.height + bounds.top - frame.top;
        if (x < 12 || x > viewport.clientWidth - 12 || y < 23 || y > viewport.clientHeight - 12) continue;
        if (!path.isPointInFill?.(new DOMPoint(lonX, latY))) continue;
        const priority = path.classList.contains("selected") ? 2 : path.dataset.measured === "true" ? 1 : 0;
        positions.push({ x, y, name, priority });
      }
      const occupied = [{ left:viewport.clientWidth - 56, right:viewport.clientWidth, top:0, bottom:153 }];
      const labels = [];
      for (const { x, y, name, priority } of positions.sort((a,b) => b.priority - a.priority || a.name.localeCompare(b.name,"ru"))) {
        const half = name.length * 4 + 10;
        const box = { left:x-half, right:x+half, top:y-24, bottom:y+9 };
        if (box.left < 0 || box.right > viewport.clientWidth || occupied.some(other =>
          box.left < other.right && box.right > other.left && box.top < other.bottom && box.bottom > other.top)) continue;
        occupied.push(box);
        const label = document.createElement("span");
        label.textContent = name;
        label.style.left = x + "px";
        label.style.top = y + "px";
        label.dataset.priority = priority;
        labels.push(label);
        if (labels.length === 8) break;
      }
      layer.replaceChildren(...labels);
    });
  }
  viewport.addEventListener("scroll", scheduleLabels, {passive:true});
  window.addEventListener("resize", scheduleLabels);

  function schemePath(boundary) {
    const polygons = boundary.type === "Polygon" ? [boundary.coordinates] : boundary.coordinates;
    return polygons.flatMap(polygon => polygon.map(ring =>
      "M" + ring.map(([lon, lat]) => schemePoint(lon, lat).map(n => n.toFixed(2)).join(",")).join("L") + "Z"
    )).join("");
  }

  function zoomScheme(zoom, point) {
    const w = viewport.clientWidth, h = viewport.clientHeight;
    const [x, y] = point || [
      1000 * (viewport.scrollLeft + w / 2) / shapes.clientWidth,
      1000 * (viewport.scrollTop + h / 2) / shapes.clientHeight,
    ];
    schemeZoom = Math.min(10, Math.max(1, zoom));
    const side = Math.min(w, h) * schemeZoom;
    shapes.style.width = shapes.style.height = side + "px";
    viewport.scrollLeft = x * side / 1000 - w / 2;
    viewport.scrollTop = y * side / 1000 - h / 2;
    scheduleLabels();
    $("pulse-plus").disabled = schemeZoom >= 10;
    $("pulse-minus").disabled = schemeZoom <= 1;
  }

  function drawScheme(districts) {
    const entries = districts.filter(d => districtBoundaries[d.name]);
    if (!entries.length) {
      scheme.hidden = true;
      $("map-report-count").textContent = "Нет районов";
      $("map-message").textContent = "Загружаем районы…";
      return;
    }
    let count = 0;
    for (const district of entries) {
      const { name } = district;
      const reading = mapReading(district);
      if (reading.hasData) count++;
      if (!schemePaths.has(name)) {
        const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
        path.setAttribute("d", schemePath(districtBoundaries[name]));
        path.setAttribute("fill-rule", "evenodd");
        path.setAttribute("vector-effect", "non-scaling-stroke");
        path.dataset.name = name;
        schemePaths.set(name, path);
      }
      const path = schemePaths.get(name);
      path.dataset.measured = String(reading.hasData);
      path.setAttribute("fill", reading.hasData ? reading.color : "#2b3536");
      path.classList.toggle("selected", name === $("map-manual-district").value);
      path.onclick = () => {
        $("map-manual-district").value = name;
        viewport.focus({ preventScroll: true });
        openDistrictSheet(name, reading.details);
      };
    }
    shapes.replaceChildren(...entries.map(d => schemePaths.get(d.name)));
    scheduleLabels();
    $("map-report-count").textContent = count + " из " + entries.length + " с данными";
    scheme.hidden = false;
    if (!schemeInitialized) {
      zoomScheme(schemeZoom, schemePoint(37.615, 55.75));
      schemeInitialized = true;
    }
  }

  $("pulse-plus").onclick = () => zoomScheme(schemeZoom * 1.6);
  $("pulse-minus").onclick = () => zoomScheme(schemeZoom / 1.6);
  $("pulse-reset").onclick = () => zoomScheme(1, [500, 500]);
  $("pulse-pick").onclick = () => {
    $("map-filters").open = true;
    $("map-manual-district").focus();
    $("map-filters").scrollIntoView({block:"center"});
  };
  $("pulse-mode").onclick = () => {
    schemeRequested = scheme.hidden;
    renderCoefficientMap(districtGroups, true);
  };

  function mapReading(district) {
    const forecastItem = district.forecast;
    const hasData = mapLayer === "forecast"
      ? hasMapForecast(forecastItem, selectedHorizon, workType)
      : district.records > 0;
    const reportCount = Number(district.report_count) || 0;
    const reporterCount = Number(district.reporters) || 0;
    const forecastScore = forecastItem
      ? scoreFor(forecastItem, selectedHorizon)
      : 0;
    const color = mapLayer === "forecast"
      ? forecastColor(forecastScore, hasData)
      : coefficientColor(district.avg_coefficient, hasData);
    const sampleCount = Number(district.records) || 0;
    const reportedAt = formatCoefficientTime(district.last_update);
    const description = mapLayer === "forecast"
      ? forecastItem
        ? isContextForecast(forecastItem)
          ? contextForecastLabel
          : !hasData ? `Нет оценки на ${selectedHorizon} мин`
          : `Сигнал: ${forecastScore}/100 · уверенность: ${forecastItem.confidence}% · наблюдений: ${forecastItem.effective_sample_count ?? forecastItem.sample_count}`
            + (hasForecastHorizon(forecastItem, selectedHorizon) ? ` · горизонт: ${selectedHorizon} мин` : " · без выбранного горизонта")
        : "Для этого района пока недостаточно данных прогноза."
      : hasData
        ? `Средний замер: ${marketReading(district.avg_coefficient)} · замеров: ${sampleCount} · последний: ${reportedAt}`
        : "Пока нет замеров коэффициента.";
    const details = reportCount
      ? `${description} Сообщений сообщества: ${reportCount}, авторов: ${reporterCount}.`
      : description;
    return { hasData, color, details };
  }

  function renderCoefficientMap(groups, force = false) {
    const renderVersion = ++coefficientMapRenderVersion;
    const badge = $("map-report-count");
    updateMapLegend();
    $("view-districts").dataset.layer = mapLayer;
    document.querySelectorAll("[data-map-layer]").forEach(button =>
      button.setAttribute("aria-pressed", String(button.dataset.mapLayer === mapLayer)));
    if (yandexMapsApiKey === null || !hasPlanFeature("map") || shell.dataset.activeView !== "districts") return;
    if (!Object.keys(districtCenters).length) return;

    const districts = groups.flatMap((group) => group.districts);
    const local = !yandexMapsApiKey || schemeRequested;
    mapContainer.hidden = local;
    scheme.hidden = !local;
    $("pulse-mode").hidden = !yandexMapsApiKey;
    $("pulse-provider").hidden = local;
    $("pulse-mode").textContent = local ? "Яндекс Карты" : "Схема";
    $("pulse-map-title").textContent = mapLayer === "coefficients"
      ? "Замеры за 2 ч" : local ? "Схема районов" : "Районы";
    $("map-message").classList.remove("map-error");
    $("map-message").replaceChildren();
    if (local) {
      drawScheme(districts);
      return;
    }
    const reportingDistricts = districts.filter((district) => (
      mapLayer === "forecast" ? hasMapForecast(district.forecast, selectedHorizon, workType) : district.records > 0
    )).length;
    const dataSignature = JSON.stringify(districts.map((district) => [
      workType, district.name,
      mapLayer,
      district.records,
      district.avg_coefficient,
      district.last_update,
      district.report_count,
      district.reporters,
      district.report_categories,
      district.forecast && scoreFor(district.forecast, selectedHorizon),
      district.forecast && district.forecast.confidence,
      district.forecast && (district.forecast.effective_sample_count ?? district.forecast.sample_count),
      district.forecast && isContextForecast(district.forecast),
      district.forecast && hasForecastHorizon(district.forecast, selectedHorizon),
      selectedHorizon,
    ]));
    badge.textContent = "Загружаем карту…";
    $("map-message").textContent = "";

    loadYandexMaps().then((ymaps) => {
      if (renderVersion !== coefficientMapRenderVersion) return;
      if (!document.querySelector("#view-districts").classList.contains("active")) {
        return;
      }
      if (!coefficientMap) {
        coefficientMap = new ymaps.Map("coefficient-map", {
          center: [55.751, 37.617],
          zoom: 8,
          controls: ["zoomControl"],
          behaviors: ["drag", "multiTouch"],
        });
        coefficientAreas = new ymaps.GeoObjectCollection();
        coefficientMap.geoObjects.add(coefficientAreas);
      }
      if (!force && dataSignature === coefficientMapDataSignature) {
        badge.textContent = `${reportingDistricts} из ${districts.length} с данными`;
        window.requestAnimationFrame(fitCoefficientMapToViewport);
        return;
      }
      coefficientAreas.removeAll();
      const bounds = [[], []];

      districts.forEach((district) => {
        const center = districtCenters[district.name];
        const boundary = districtBoundaries[district.name];
        if (!center || !boundary) return;
        const coordinates = [center.lat, center.lon];
        bounds[0][0] = bounds[0][0] === undefined
          ? coordinates[0] : Math.min(bounds[0][0], coordinates[0]);
        bounds[0][1] = bounds[0][1] === undefined
          ? coordinates[1] : Math.min(bounds[0][1], coordinates[1]);
        bounds[1][0] = bounds[1][0] === undefined
          ? coordinates[0] : Math.max(bounds[1][0], coordinates[0]);
        bounds[1][1] = bounds[1][1] === undefined
          ? coordinates[1] : Math.max(bounds[1][1], coordinates[1]);

        const { hasData, color, details } = mapReading(district);
        const area = new ymaps.GeoObject({
          geometry: {
            type: boundary.type,
            coordinates: toYandexCoordinates(boundary),
          },
          properties: {
            hintContent: district.name + " · " + details,
          },
        }, {
          fillColor: color,
          fillOpacity: hasData ? 0.45 : 0.06,
          strokeColor: "#52616d",
          strokeOpacity: 0.9,
          strokeWidth: 1,
          openBalloonOnClick: false,
        });
        area.events.add("click", () => openDistrictSheet(district.name, details));
        coefficientAreas.add(area);
      });

      if (bounds[0].length && !coefficientMapHasInitialBounds) {
        coefficientMap.setBounds(bounds, { checkZoomRange: true, zoomMargin: 20 });
        coefficientMapHasInitialBounds = true;
      }
      coefficientMapDataSignature = dataSignature;
      badge.textContent = `${reportingDistricts} из ${districts.length} с данными`;
      const message = $("map-message");
      message.classList.remove("map-error");
      message.replaceChildren();
      window.requestAnimationFrame(fitCoefficientMapToViewport);
    }).catch(() => {
      if (renderVersion !== coefficientMapRenderVersion) return;
      if (shell.dataset.activeView !== "districts") return;
      schemeRequested = true;
      renderCoefficientMap(districtGroups);
      $("map-message").textContent = "Яндекс Карты недоступны. Открыта схема районов.";

    });
  }

  function applyDistrictSearch() {
    const query = $("district-search").value.trim().toLocaleLowerCase("ru");
    let visibleGroups = 0;
    document.querySelectorAll(".district-group").forEach((group) => {
      const titleMatches = group.querySelector(".okrug-title").textContent
        .toLocaleLowerCase("ru").includes(query);
      let visibleRows = 0;
      group.querySelectorAll(".district-row").forEach((row) => {
        const matches = !query || titleMatches
          || row.querySelector(".district-name").textContent
            .toLocaleLowerCase("ru").includes(query);
        row.hidden = !matches;
        if (matches) visibleRows += 1;
      });
      group.hidden = visibleRows === 0;
      if (visibleRows) visibleGroups += 1;
      if (query && visibleRows) group.open = true;
    });
    const empty = document.querySelector(".district-empty");
    if (empty) empty.hidden = visibleGroups > 0;
  }

  let selectedHorizon = 60;
  let currentForecast = null;
  let forecastWeatherApplied = false;

  function scoreFor(item, horizon) {
    const value = item.horizons ? item.horizons[String(horizon)] : undefined;
    return Number(value === undefined || value === null ? item.score || 0 : value);
  }

  const contextForecastLabel = "Городской ориентир, нет наблюдений";

  function isContextForecast(item) {
    return item.method === "poi_baseline" || item.method === "taxi_context_baseline"
      || item.sample_count === 0;
  }

  function hasForecastHorizon(item, horizon) {
    return !isContextForecast(item) && Number.isFinite(item.horizons?.[String(horizon)]);
  }

  function hasMapForecast(item, horizon, role) {
    return Boolean(item && !isContextForecast(item)
      && (role !== "taxi" || hasForecastHorizon(item, horizon)));
  }

  function forecastDistrictLookup(forecast) {
    // Nearby candidates outside the citywide top seven must also appear on
    // the map; the full card wins when both collections contain the district.
    return new Map([
      ...(forecast?.after_delivery_candidates || []),
      ...(forecast?.items || []),
    ].map((item) => [item.district, item]));
  }

  function rankingScore(item, horizon) {
    return item.ranking_horizons?.[String(horizon)] ?? scoreFor(item, horizon);
  }

  function compareForecastItems(a, b, horizon) {
    return Number(isContextForecast(a)) - Number(isContextForecast(b))
      || rankingScore(b, horizon) - rankingScore(a, horizon)
      || (Number(b.confidence) || 0) - (Number(a.confidence) || 0)
      || (b.score_base ?? b.score ?? 0) - (a.score_base ?? a.score ?? 0)
      || a.district.localeCompare(b.district, "ru");
  }

  function updateWeatherBadge(weather) {
    if (!weather || typeof weather.temperature !== "number") return;
    const badge = $("city-weather");
    if (!badge) return;
    forecastWeatherApplied = true;
    const parts = [weather.emoji, weather.text, `${Math.round(weather.temperature)} °C`]
      .filter(Boolean)
      .join(" ");
    badge.textContent = `${parts} · Open-Meteo`;
    badge.classList.remove("unavailable");
    const outlook = $("city-weather-outlook");
    if (outlook) {
      const periods = Array.isArray(weather.forecast) ? weather.forecast : [];
      outlook.textContent = periods.length
        ? `Далее: ${periods.map((period) => {
          const temperature = typeof period.temperature === "number"
            ? ` ${Math.round(period.temperature)}°`
            : "";
          const probability = typeof period.precipitation_probability === "number"
            && period.precipitation_probability > 0
            ? ` · ${Math.round(period.precipitation_probability)}% осадков`
            : "";
          return `${period.time} ${period.emoji || ""}${temperature}${probability}`;
        }).join(" · ")}`
        : "";
      outlook.hidden = periods.length === 0;
    }
  }

  function renderCourierOcrObservations(id, observations = [], showEmpty = false) {
    const container = $(id);
    container.replaceChildren();
    container.hidden = !showEmpty && observations.length === 0;
    if (container.hidden) return;

    const panel = document.createElement("details");
    panel.className = "card";
    const title = document.createElement("summary");
    title.textContent = observations.length
      ? `Личные надбавки за 72 ч · районов: ${observations.length}`
      : "Личные надбавки за 72 ч · мало данных";
    panel.append(title);
    const intro = document.createElement("p");
    intro.className = "forecast-note";
    intro.textContent = observations.length
      ? "Подтверждённые заказы Яндекс Про. Надбавка за спрос в п. п., отдельно от прогноза по городу."
      : "Укажи район забора в истории заказа, чтобы увидеть наблюдение здесь.";
    panel.append(intro);

    const format = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });
    for (const sample of [...observations].sort((a, b) => b.latest_at.localeCompare(a.latest_at))) {
      const row = document.createElement("p");
      row.className = "forecast-note";
      const count = sample.orders === 1 ? "1 наблюдение · мало данных" : `наблюдений: ${sample.orders} · медиана`;
      row.textContent = `${sample.district} · ${format.format(sample.median_pp)} п. п. · ${count} · ${sample.latest_at.slice(5, 16)} МСК`;
      panel.append(row);
    }
    container.append(panel);
  }

  function renderRecommendations(forecast) {
    const container = $("recommendations");
    if (!forecast) {
      currentForecast = null;
      renderNowDecision(null);
      $("horizon-switch").hidden = true;
      $("forecast-chip").hidden = true;
      $("forecast-eyebrow").textContent = "РАСШИРЕННЫЙ ПРОГНОЗ";
      $("forecast-title").textContent = "Спрос по районам";
      $("forecast-note").textContent =
        "Базовая статистика доступна бесплатно. Прогноз, карта и наблюдения входят в Premium.";
      $("open-all-districts").hidden = true;
      $("after-delivery").hidden = true;
      $("pickup-delay-panel").hidden = true;
      container.replaceChildren();
      const card = document.createElement("article");
      card.className = "forecast-upgrade-card";
      const title = document.createElement("strong");
      title.textContent = "Узнавай, где выше спрос";
      const description = document.createElement("p");
      description.textContent =
        "Открой тариф Premium, чтобы смотреть прогноз и коэффициенты по районам.";
      const action = document.createElement("button");
      action.className = "primary-button";
      action.type = "button";
      action.textContent = "Открыть Premium";
      action.addEventListener("click", () => showSubscriptionScreen(currentSubscription));
      card.append(title, description, action);
      container.appendChild(card);
      return;
    }

    const items = forecast.items || [];
    currentForecast = forecast;
    $("open-all-districts").hidden = false;
    updateWeatherBadge(forecast.weather);
    const horizonButtons = [...document.querySelectorAll("#horizon-switch [data-horizon]")];
    for (const button of horizonButtons) {
      button.disabled = !items.some((item) => hasForecastHorizon(item, Number(button.dataset.horizon)));
    }
    const available = horizonButtons.filter((button) => !button.disabled);
    if (available.length && !available.some((button) => Number(button.dataset.horizon) === selectedHorizon)) {
      selectedHorizon = Number(available[0].dataset.horizon);
    }
    for (const button of horizonButtons) {
      const active = !button.disabled && Number(button.dataset.horizon) === selectedHorizon;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
    }
    $("horizon-switch").hidden = !available.length;
    renderNowDecision(forecast);
    $("forecast-chip").hidden = forecast.method !== "poi_baseline";
    $("forecast-title").textContent = forecast.work_type === "taxi" && available.length
      ? `Сигнал спроса на такси · ${selectedHorizon} мин`
      : forecast.title || "Перспективные районы";
    $("forecast-eyebrow").textContent = forecast.work_type === "taxi"
      ? available.length ? "ПРОГНОЗ СПРОСА" : "ГОРОДСКОЙ ОРИЕНТИР"
      : "ЛИЧНАЯ АНАЛИТИКА";
    $("forecast-note").textContent = forecast.note || "";
    $("courier-shift-insights").hidden = workType !== "courier" || !hasPlanFeature("advanced_analytics");
    $("after-delivery").hidden = false;
    $("pickup-delay-panel").hidden = workType !== "courier";
    $("delivered-district-label").textContent = workType === "taxi"
      ? "После высадки пассажира в районе"
      : "После доставки в районе";
    $("delivered-district").options[0].textContent = workType === "taxi"
      ? "Выбери район высадки пассажира"
      : "Выбери район доставки";
    $("courier-alert-settings").hidden = workType !== "courier";
    renderPickupDelaySignals(forecast);
    renderAfterDeliveryRecommendation(forecast);
    container.replaceChildren();
    (forecast.hints || []).forEach((text) => {
      const hint = document.createElement("p");
      hint.className = "forecast-hint";
      hint.textContent = text;
      container.appendChild(hint);
    });
    if (forecast.transport_context && forecast.work_type === "courier") {
      const context = document.createElement("p");
      context.className = "forecast-hint";
      context.textContent = forecast.transport_context;
      container.appendChild(context);
    }
    if (!items.length) {
      const empty = document.createElement("p");
      empty.className = "empty-note";
      empty.textContent = forecast.empty_message || "Пока недостаточно данных для оценки.";
      container.appendChild(empty);
      return;
    }

    const ranked = [...items].sort(
      (a, b) => (forecast.work_type === "taxi"
        ? Number(hasMapForecast(b, selectedHorizon, "taxi")) - Number(hasMapForecast(a, selectedHorizon, "taxi")) : 0)
        || compareForecastItems(a, b, selectedHorizon)
    );
    ranked.forEach((item, index) => {
      const card = document.createElement("article");
      card.className = "recommendation";
      const rank = document.createElement("span");
      rank.className = "recommendation-rank";
      rank.textContent = String(index + 1);
      const info = document.createElement("div");
      const name = document.createElement("p");
      name.className = "recommendation-name";
      name.textContent = item.district;
      const note = document.createElement("span");
      note.className = "recommendation-note";
      const metricName = item.metric_type === "orders_per_hour"
        ? "заказов/ч"
        : "доход/ч";
      const trendLabels = forecast.work_type === "taxi" ? {
        rising: "коэффициент растёт",
        falling: "коэффициент снижается",
        steady: "коэффициент стабилен",
        unknown: "динамика неизвестна",
      } : {
        rising: `${metricName} выше`,
        falling: `${metricName} ниже`,
        steady: `${metricName} стабилен`,
        unknown: "недостаточно истории для динамики",
      };
      if (isContextForecast(item)) {
        note.textContent = contextForecastLabel;
      } else {
        note.textContent = `${item.effective_sample_count ?? item.sample_count} наблюдений · уверенность ${item.confidence}% · ${trendLabels[item.trend] || trendLabels.unknown}`;
      }
      const metric = document.createElement("span");
      metric.className = "forecast-metric";
      if (!isContextForecast(item) && item.current_coefficient !== undefined) {
        const measured = item.current_coefficient === null
          ? `История ${item.historical_coefficient}x`
          : `Свежие замеры ${item.current_coefficient}x`
            + (Number.isFinite(item.latest_report_minutes_ago) ? ` · ${item.latest_report_minutes_ago} мин назад` : "");
        metric.textContent = item.predicted_coefficient !== undefined
          ? `${measured} · оценка ${item.predicted_coefficient}x` : measured;
      } else if (item.method === "taxi_context_baseline") {
        metric.textContent = "события / прилёты, не коэффициент такси";
      } else if (item.metric_label === "плотность заведений") {
        metric.textContent = "плотность кафе и магазинов";
      } else if (!isContextForecast(item)) {
        const periodLabel = {
          similar_time: "похожие смены",
          recent_45: "последние 45 дней",
          history_90: "за 90 дней",
        }[item.rate_period] || "за 90 дней";
        const details = [];
        if (item.orders_per_hour !== null && item.orders_per_hour !== undefined) {
          details.push(`${item.orders_per_hour} заказов/ч`);
        }
        if (item.net_income_per_hour !== null && item.net_income_per_hour !== undefined) {
          const basis = item.metric_type === "orders_per_hour" && item.income_sample_count != null
            ? " (смен с расходами: " + item.income_sample_count + ")" : "";
          details.push(orderCurrency.format(item.net_income_per_hour) + "/ч чистыми" + basis);
        } else if (item.metric_type === "orders_per_hour") {
          details.push("чистый доход неизвестен");
        }
        if (Number.isFinite(item.economic_profit_per_hour) && item.economic_profit_per_hour !== item.net_income_per_hour) {
          details.push(`${currency.format(item.economic_profit_per_hour)}/ч с амортизацией`);
        }
        if (item.ranking_basis && item.ranking_basis !== "observed" && Number.isFinite(item.ranking_rate)) {
          const estimate = item.metric_type === "orders_per_hour"
            ? `${item.ranking_rate} заказов/ч` : `${currency.format(item.ranking_rate)}/ч`;
          details.push(`сглаженная оценка: ${estimate}`);
        }
        metric.textContent = `Рейтинг по ${item.metric_label || "истории смен"} · ${periodLabel}: ${details.join(" · ")}`;
      }
      const track = document.createElement("div");
      track.className = "forecast-score-track";
      const displayScore = scoreFor(item, selectedHorizon);
      const fill = document.createElement("span");
      fill.style.width = `${displayScore}%`;
      track.appendChild(fill);
      info.append(name, note, metric);
      if (item.signals && item.signals.length) {
        const signalList = document.createElement("div");
        signalList.className = "forecast-signals";
        item.signals.forEach((label, signalIndex) => {
          const signal = document.createElement("span");
          signal.className = signalIndex === 0
            ? "forecast-signal forecast-signal-primary"
            : "forecast-signal";
          signal.textContent = label;
          signalList.appendChild(signal);
        });
        info.appendChild(signalList);
      }
      if (!isContextForecast(item) && item.score_base !== undefined && Number(item.score_base) !== Number(item.score)) {
        const delta = document.createElement("span");
        delta.className = "score-delta";
        delta.textContent = `база ${item.score_base} → ${item.score} с погодой`;
        info.append(delta);
      }
      const hasDisplayScore = hasMapForecast(item, selectedHorizon, forecast.work_type);
      if (hasDisplayScore) info.append(track);
      else if (!isContextForecast(item)) {
        const unavailable = document.createElement("span");
        unavailable.className = "forecast-note";
        unavailable.textContent = `Нет оценки на ${selectedHorizon} мин`;
        info.append(unavailable);
      }
      const score = document.createElement("strong");
      score.className = "recommendation-coef";
      score.textContent = hasDisplayScore ? `${displayScore}/100` : "";
      card.append(rank, info, score);
      container.appendChild(card);
    });
    container.appendChild(renderMethod(forecast));
  }

  function renderNowDecision(forecast) {
    const title = $("now-decision-title");
    const copy = $("now-decision-copy");
    const income = $("now-decision-income");
    const confidence = $("now-decision-confidence");
    const badge = $("now-decision-badge");
    if (!title || !copy || !income || !confidence) return;
    if (!forecast && !hasPlanFeature("map")) {
      title.textContent = "Сравнение районов";
      copy.textContent = "Карта и прогноз доступны в Premium. Для плана смены и учёта заказов подписка не нужна.";
      income.textContent = "";
      confidence.textContent = "";
      if (badge) badge.textContent = "PREMIUM";
      return;
    }
    if (!forecast || !(forecast.items || []).length) {
      title.textContent = "Пока недостаточно данных";
      copy.textContent = "Добавь результаты смен — MOVENTA начнёт сравнивать районы по твоей реальной выгоде.";
      income.textContent = "Нужны смены";
      confidence.textContent = "Персональный прогноз ещё не готов";
      if (badge) badge.textContent = "MOVENTA";
      return;
    }
    const items = forecast.items.filter((item) => forecast.work_type !== "taxi"
      || isContextForecast(item) || hasForecastHorizon(item, selectedHorizon)).sort(
      (a, b) => compareForecastItems(a, b, selectedHorizon)
    );
    if (!items.length) {
      title.textContent = `Нет оценки на ${selectedHorizon} мин`;
      copy.textContent = "Для выбранного горизонта не хватает данных.";
      income.textContent = "Нет оценки дохода";
      confidence.textContent = "Мало данных";
      if (badge) badge.textContent = "ОРИЕНТИР";
      return;
    }
    const best = items[0];
    const net = best.metric_type === "net_income_per_hour"
       && best.ranking_basis && best.ranking_basis !== "observed"
       ? best.ranking_rate : best.net_income_per_hour;
    const hasNet = Number.isFinite(net);
    const confidenceValue = Number(best.confidence) || 0;
    const isReliable = confidenceValue >= 45;
    const peers = items.filter((item) =>
      isContextForecast(item) === isContextForecast(best)
      && (!isContextForecast(best) || item.method === best.method)
      && Math.abs(rankingScore(best, selectedHorizon) - rankingScore(item, selectedHorizon)) <= 2
      && (Number(item.confidence) >= 45) === isReliable);
    const names = peers.slice(0, 3).map((item) => item.district).join(", ");
    if (best.method === "taxi_context_baseline") {
      title.textContent = "Городские сигналы";
      copy.textContent = `${names}. Мероприятия или прилёты дают косвенный контекст. Замеров такси пока нет.`;
      income.textContent = "Нет оценки дохода";
      confidence.textContent = "Косвенные данные";
      if (badge) badge.textContent = "КОНТЕКСТ";
      return;
    }
    if (best.method === "poi_baseline") {
      title.textContent = "Районы с потенциалом";
      const snapshot = best.poi_snapshot_date ? ` · снимок ${best.poi_snapshot_date}` : "";
      copy.textContent = `${names}. OpenStreetMap${snapshot}. Ориентир по заведениям, без замеров заказов и дохода.`;
      income.textContent = "Нет оценки дохода";
      confidence.textContent = "Косвенные данные";
      if (badge) badge.textContent = "ОРИЕНТИР";
      return;
    }
    if (isContextForecast(best)) {
      title.textContent = "Городской ориентир";
      copy.textContent = contextForecastLabel;
      income.textContent = "Нет оценки дохода";
      confidence.textContent = "Косвенные данные";
      if (badge) badge.textContent = "ОРИЕНТИР";
      return;
    }
    if (!isReliable || peers.length > 1) {
      title.textContent = peers.length > 1 ? "Районы с близкими оценками" : "Районы с потенциалом";
      copy.textContent = !isReliable && peers.length === 1
        ? "Данных пока недостаточно, чтобы выделить один район."
        : `${names}. Разница в оценках мала.`;
      income.textContent = "Сравни районы";
      confidence.textContent = isReliable ? "Близкие оценки" : "Мало данных";
      if (badge) badge.textContent = "ОРИЕНТИР";
      return;
    }
    const taxi = forecast.work_type === "taxi";
    const byOrders = best.metric_type === "orders_per_hour";
    title.textContent = taxi
      ? `На ${selectedHorizon} мин: ${best.district}` : "По истории смен · " + best.district;
    copy.textContent = taxi ? "Сигнал спроса по замерам такси. Заработок и расходы на переезд не рассчитаны."
      : byOrders ? "Сравнение по заказам в час. Расходы нужны для отдельной оценки дохода."
        : "Сравнение по чистому доходу за час в сменах с известными расходами.";
    income.textContent = taxi ? "Спрос · " + scoreFor(best, selectedHorizon) + "/100"
      : byOrders && Number.isFinite(best.orders_per_hour) ? best.orders_per_hour + " заказов/ч · по истории"
      : hasNet ? currency.format(net) + "/ч · ориентир по истории" : "Нет оценки дохода";
    confidence.textContent = "Уверенность · " + confidenceValue + "%";
    if (badge) badge.textContent = "MOVENTA";
  }

  function renderPickupDelaySignals(forecast) {
    const panel = $("pickup-delay-panel");
    const list = $("pickup-delay-list");
    list.replaceChildren();
    const signals = forecast.pickup_delay_signals || [];
    panel.hidden = forecast.work_type !== "courier" || signals.length === 0;
    signals.forEach((signal) => {
      const row = document.createElement("p");
      const corroboration = signal.corroborating_reporters >= 2
        ? `подтвердили ${signal.corroborating_reporters} курьера`
        : signal.corroborating_reporters === 1
          ? "одно свежее сообщение"
          : "нет свежего подтверждения";
      row.textContent = `${signal.district} · ${corroboration} · ${signal.reported_minutes_ago} мин назад`;
      list.appendChild(row);
    });
  }

  function straightLineKm(first, second) {
    const radians = (degrees) => degrees * Math.PI / 180;
    const lat1 = radians(first.lat);
    const lat2 = radians(second.lat);
    const deltaLat = lat2 - lat1;
    const deltaLon = radians(second.lon - first.lon);
    const a = Math.sin(deltaLat / 2) ** 2
      + Math.cos(lat1) * Math.cos(lat2) * Math.sin(deltaLon / 2) ** 2;
    return 6371 * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
  }

  function renderAfterDeliveryRecommendation(forecast) {
    const result = $("after-delivery-result");
    if (!forecast) return;
    const originName = $("delivered-district").value;
    const origin = districtCenters[originName];
    if (!origin) {
      result.textContent = "Выбери район высадки или доставки, чтобы посмотреть ближайшие выгодные районы.";
      return;
    }
    if (forecast.status !== "available") {
      result.textContent = "Для надёжного ориентира пока мало данных; рекомендацию не показываем.";
      return;
    }
    const nearby = (forecast.after_delivery_candidates || forecast.items || [])
      .filter((item) => item.district !== originName && districtCenters[item.district]
        && Number(item.confidence) >= 45
        && !isContextForecast(item) && hasForecastHorizon(item, selectedHorizon))
      .map((item) => ({
        ...item,
        straightLineKm: straightLineKm(origin, districtCenters[item.district]),
      }))
      .filter((item) => item.straightLineKm <= 5)
      .sort((a, b) => compareForecastItems(a, b, selectedHorizon));
    if (!nearby.length) {
      result.textContent = `На ${selectedHorizon} мин рядом нет района с достаточно надёжными данными. Рекомендации пока нет.`;
      return;
    }
    const best = nearby[0];
    const bestScore = scoreFor(best, selectedHorizon);
    if (forecast.work_type === "taxi") {
      const current = forecastDistrictLookup(forecast).get(originName);
      const evidence = `наблюдений: ${best.sample_count} · уверенность: ${best.confidence}%`;
      if (!current || !hasForecastHorizon(current, selectedHorizon) || !(Number(current.confidence) >= 45)) {
        result.textContent = `На ${selectedHorizon} мин: рядом ${best.district} — ${bestScore}/100, ${evidence}. По району высадки мало данных для сравнения. Рекомендации ехать нет.`;
        return;
      }
      const currentScore = scoreFor(current, selectedHorizon);
      if (bestScore <= currentScore) {
        result.textContent = `На ${selectedHorizon} мин: в районе высадки ${currentScore}/100, лучший соседний район — ${bestScore}/100. По прогнозу преимущества переезда нет.`;
        return;
      }
      result.textContent = `На ${selectedHorizon} мин: ${best.district} — ${bestScore}/100 против ${currentScore}/100 в районе высадки · ${evidence} · около ${best.straightLineKm.toFixed(1)} км по прямой от центра района. Баллы отражают прогноз спроса. Расходы на переезд и заработок не рассчитываются.`;
      return;
    }
    result.textContent = `На ${selectedHorizon} мин: ${best.district} — относительный балл ${bestScore}/100, уверенность ${best.confidence}%, около ${best.straightLineKm.toFixed(1)} км по прямой от центра района. Это не маршрут, ETA или гарантия заказа.`;
  }

  function renderMethod(forecast) {
    const factorLabels = {
      weather: "погода",
      poi_density: "плотность заведений",
      airports: "аэропорты",
      events: "мероприятия",
      traffic: "пробки TomTom",
      reports: "сообщения водителей",
    };
    const factors = forecast.factors || {};
    const used = Object.entries(factorLabels)
      .filter(([key]) => factors[key])
      .map(([, label]) => label);

    const block = document.createElement("details");
    block.className = "forecast-method";
    const summary = document.createElement("summary");
    summary.textContent = "Как считается прогноз";
    const first = document.createElement("p");
    first.textContent = used.length
      ? `Сейчас участвуют: ${used.join(", ")}.`
      : "Внешние данные сейчас недоступны, оценка построена по вашей истории.";
    const second = document.createElement("p");
    second.textContent = forecast.work_type === "courier"
      ? "Балл 0–100 — относительная оценка районов по вашей истории смен и доступным сигналам, а не коэффициент Яндекс Про. Приложение не видит число активных курьеров и закрытый алгоритм сервиса. Погода, дорожная доступность, время, заведения, мероприятия и сообщения курьеров помогают оценить спрос, но не гарантируют число заказов."
      : !(forecast.items || []).some((item) => !isContextForecast(item))
        ? "Городской ориентир основан на косвенных сигналах. Наблюдений и прогноза по времени пока нет."
        : "Балл 0–100 сравнивает районы между собой, это не число заказов. 60 минут — основная оценка, 30 и 120 показывают ожидаемый сдвиг по типичному профилю суток. Пробки TomTom отражают дорожную обстановку, а не наблюдаемое число заказов.";
    block.append(summary, first, second);
    return block;
  }

  $("horizon-switch").addEventListener("click", (event) => {
    const button = event.target.closest("[data-horizon]");
    if (!button || button.disabled) return;
    selectedHorizon = Number(button.dataset.horizon);
    document.querySelectorAll("#horizon-switch .horizon-button").forEach((el) => {
      el.classList.toggle("active", el === button);
    });
    if (currentForecast) {
      renderRecommendations(currentForecast);
      renderDistricts(districtGroups, currentForecast);
    }
  });
  $("map-layer").addEventListener("change", (event) => {
    mapLayer = event.currentTarget.value;
    renderDistricts(districtGroups, currentForecast);
  });
  $("delivered-district").addEventListener("change", () => {
    if (currentForecast) renderAfterDeliveryRecommendation(currentForecast);
  });

  function renderChart(chart, container = $("week-chart")) {
    container.replaceChildren();
    if (!chart.length) {
      const empty = document.createElement("p");
      empty.className = "empty-note";
      empty.textContent = "Динамика доступна с расширенной аналитикой.";
      container.appendChild(empty);
      return;
    }
    const max = Math.max(1, ...chart.map((day) => Math.abs(day.net_income)));
    const dayDetail = document.createElement("p");
    dayDetail.className = "pulse-day";
    dayDetail.setAttribute("role","status");
    container.appendChild(dayDetail);
    dayDetail.textContent = "Выбери день, чтобы увидеть точную сумму";
    chart.forEach((day) => {
      const column = document.createElement("button");
      column.type = "button";
      column.className = "chart-day";
      const value = document.createElement("span");
      value.className = "chart-value";
      const absent = day.has_records === false;
      const unknown = day.net_income == null;
      const valueLabel = absent ? "Нет записей" : unknown ? "Проверь расходы и сверку заказов" : orderCurrency.format(day.net_income);
      value.textContent = absent ? "—" : unknown ? "?" : compactMoney(day.net_income);
      value.title = valueLabel;
      value.setAttribute("aria-label", valueLabel);
      const track = document.createElement("div");
      track.className = "chart-track";
      const bar = document.createElement("div");
      bar.className = `chart-bar${day.net_income < 0 ? " negative" : ""}`;
      bar.style.height = `${Math.abs(day.net_income) / max * 72}px`;
      bar.title = valueLabel;
      bar.hidden = absent || unknown || day.net_income === 0;
      const description = day.date.split("-").reverse().join(".") + " · " + valueLabel;
      column.setAttribute("aria-label", description);
      column.setAttribute("aria-pressed", "false");
      column.addEventListener("click", () => {
        container.querySelector('[aria-pressed="true"]')?.setAttribute("aria-pressed", "false");
        column.setAttribute("aria-pressed", "true");
        dayDetail.textContent = description;
      });
      track.appendChild(bar);
      const label = document.createElement("span");
      label.className = "chart-label";
      label.textContent = new Intl.DateTimeFormat("ru-RU", { weekday: "short" })
        .format(new Date(`${day.date}T12:00:00`)).replace(".", "");
      column.append(value, track, label);
      container.appendChild(column);
    });
  }

  function renderWeekdayEfficiency(items) {
    const container = $("weekday-efficiency");
    container.replaceChildren();
    const orderedDays = [1, 2, 3, 4, 5, 6, 0];
    const labels = ["вс", "пн", "вт", "ср", "чт", "пт", "сб"];
    const byDay = new Map(items.map((item) => [item.weekday, item]));
    orderedDays.forEach((day) => {
      const item = byDay.get(day);
      if (!item) return;
      const row = document.createElement("div");
      row.className = "weekday-row";
      const label = document.createElement("span");
      label.textContent = labels[day];
      const detail = document.createElement("span");
      detail.textContent = `${currency.format(item.net_income_per_hour)}/ч · ${item.hours_worked} ч`;
      row.append(label, detail);
      container.appendChild(row);
    });
    if (!container.childElementCount) {
      const empty = document.createElement("p");
      empty.className = "empty-note";
      empty.textContent = "Добавляй смены, чтобы сравнить эффективность по дням.";
      container.appendChild(empty);
    }
  }

  function renderExpenseBreakdown(expenses, total) {
    const container = $("expense-breakdown");
    container.replaceChildren();
    const labels = [
      ["fuel_cost", "Топливо"],
      ["commission_cost", "Комиссии"],
      ["maintenance_cost", "Обслуживание"],
      ["rental_cost", "Аренда"],
      ["insurance_cost", "Страхование"],
      ["tax_cost", "Налоги"],
      ["depreciation_cost", "Амортизация"],
      ["charging_cost", "Зарядка"],
      ["connectivity_cost", "Связь"],
      ["other_cost", "Другие"],
    ];
    labels.forEach(([key, label]) => {
      const amount = expenses[key] || 0;
      const row = document.createElement("div");
      row.className = "expense-row";
      const meta = document.createElement("div");
      meta.className = "expense-meta";
      const name = document.createElement("span");
      name.textContent = label;
      const value = document.createElement("strong");
      value.textContent = currency.format(amount);
      meta.append(name, value);
      const track = document.createElement("div");
      track.className = "expense-track";
      const fill = document.createElement("div");
      fill.className = "expense-fill";
      fill.style.width = `${total ? Math.min(amount / total * 100, 100) : 0}%`;
      track.appendChild(fill);
      row.append(meta, track);
      container.appendChild(row);
    });
  }

  function compactMoney(amount) {
    const abs = Math.abs(amount);
    const prefix = amount < 0 ? "−" : "";
    if (abs >= 10000) return `${prefix}${(abs / 1000).toFixed(0)}к`;
    if (abs >= 1000) return `${prefix}${(abs / 1000).toFixed(1)}к`;
    return `${prefix}${Math.round(abs)}`;
  }

  function renderFinancePreview(shifts) {
    const container = $("finance-preview");
    container.replaceChildren();
    if (!shifts.length) {
      const empty = document.createElement("p");
      empty.className = "empty-note";
      empty.textContent = "Записей за этот период пока нет.";
      container.append(empty);
      return;
    }
    for (const shift of shifts.slice(0, 3)) {
      const row = document.createElement("div");
      row.className = "compact-preview-row";
      const title = document.createElement("span");
      title.textContent = shift.source === "screenshot_orders" ? "Заказы за день" : shift.district || "Смена";
      const day = document.createElement("small");
      day.textContent = formatDate(shift.work_date || shift.started_at || shift.timestamp);
      const value = document.createElement("strong");
      const amount = shift.gross_income + shift.tips;
      value.textContent = orderCurrency.format(amount);
      value.setAttribute("aria-label", "Выручка " + value.textContent);
      row.append(title, day, value);
      container.append(row);
    }
  }

  function renderShifts(container, shifts, emptyMessage, editable = false) {
    container.replaceChildren();
    if (!shifts.length) {
      const empty = document.createElement("p");
      empty.className = "empty-note";
      empty.textContent = emptyMessage;
      container.appendChild(empty);
      return;
    }

    shifts.forEach((shift) => {
      const expenses = Number(shift.fuel_cost) + Number(shift.commission_cost)
        + Number(shift.maintenance_cost) + Number(shift.other_cost)
        + Number(shift.rental_cost || 0) + Number(shift.insurance_cost || 0)
        + Number(shift.tax_cost || 0) + Number(shift.charging_cost || 0)
        + Number(shift.connectivity_cost || 0);
      const net = shift.cash_expenses_known !== 1 ? null
        : shift.net_income ?? (Number(shift.gross_income) + Number(shift.tips) - expenses);
      const row = document.createElement("article");
      row.className = "shift-row";
      const info = document.createElement("div");
      info.className = "shift-info";
      const title = document.createElement("p");
      title.className = "shift-title";
      const screenshotOrders = shift.source === "screenshot_orders";
      title.textContent = screenshotOrders
        ? "Отдельные заказы"
        : shift.district || "Смена без района";
      const subtitle = document.createElement("span");
      subtitle.className = "shift-subtitle";
      const shiftDate = shift.work_date || shift.started_at || shift.timestamp;
      const details = [formatDate(shiftDate)];
      if (!screenshotOrders) details.push(`${shift.hours_worked || 0} ч`);
      if (screenshotOrders || workType === "courier") {
        details.push(shift.orders_count_known
          ? `${shift.orders_count || 0} заказов`
          : "число заказов не записано");
        if (Number(shift.distance_km) > 0) {
          details.push(`${Number(shift.distance_km).toLocaleString("ru-RU")} км`);
        }
        if (screenshotOrders) details.push("учтённые выплаты");
      }
      if (!screenshotOrders && net === null) details.push("расходы не уточнены");
      subtitle.textContent = details.join(" · ");
      info.append(title, subtitle);
      const money = document.createElement("div");
      money.className = "shift-money";
      const netValue = document.createElement("strong");
      netValue.className = screenshotOrders || net === null ? "shift-net" : `shift-net ${net >= 0 ? "positive" : "negative"}`;
      netValue.textContent = screenshotOrders || net === null ? "—" : orderCurrency.format(net);
      const gross = document.createElement("span");
      gross.className = "shift-gross";
      gross.textContent = `выручка ${orderCurrency.format(Number(shift.gross_income) + Number(shift.tips))}`;
      money.append(netValue, gross);
      row.append(info, money);
      if (editable && !screenshotOrders) {
        const edit = document.createElement("button");
        edit.className = "text-button shift-edit-button";
        edit.type = "button";
        edit.textContent = "Изменить";
        edit.addEventListener("click", () => beginShiftEdit(shift));
        row.appendChild(edit);
      }
      container.appendChild(row);
    });
  }

  function beginShiftEdit(shift) {
    if (!setView("shifts") || !confirmLeave()) return;
    const form = $("shift-form");
    completingActiveShiftId = null;
    editingShiftId = Number(shift.id);
    syncShiftHoursInput();
    [
      "gross_income", "tips", "fuel_cost", "commission_cost",
      "maintenance_cost", "other_cost", "rental_cost", "insurance_cost",
      "tax_cost", "depreciation_cost", "charging_cost", "connectivity_cost",
      "hours_worked", "distance_km",
    ].forEach((field) => {
      form.elements[field].value = shift[field] ?? 0;
    });
    form.elements.district.value = shift.district || "";
    form.elements.work_date.value = (
      shift.work_date || shift.started_at || shift.timestamp || getMoscowDateValue()
    ).slice(0, 10);
    form.elements.started_at.value = shift.started_at
      ? shift.started_at.replace(" ", "T").slice(0, 16)
      : "";
    form.elements.orders_count.value = shift.orders_count_known
      ? String(shift.orders_count || 0)
      : "";
    form.elements.edit_reason.value = "";
    $("shift-expenses-known").checked = shift.cash_expenses_known === 1;
    form.elements.edit_reason.required = true;
    $("shift-edit-reason-field").hidden = false;
    $("shift-page-title").textContent = "Исправить смену";
    $("shift-form-title").textContent = "Редактирование";
    $("save-shift").textContent = "Сохранить изменения →";
    $("cancel-shift-edit").hidden = false;
    $("shift-message").textContent =
      "Укажи причину изменения — она сохранится в истории правок.";
    updateShiftPreview();
    form.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function resetShiftEditMode() {
    editingShiftId = null;
    completingActiveShiftId = null;
    syncShiftHoursInput();
    $("shift-edit-reason-field").hidden = true;
    $("shift-form").elements.edit_reason.required = false;
    $("shift-form").elements.edit_reason.value = "";
    $("shift-page-title").textContent = "Новая смена";
    $("shift-form-title").textContent = "Доходы";
    $("save-shift").textContent = "Сохранить смену →";
    $("cancel-shift-edit").hidden = true;
  }

  function formatDate(value) {
    if (typeof value !== "string" || !value.trim()) return "дата неизвестна";
    const normalized = value.trim().replace(" ", "T");
    const dateOnly = /^\d{4}-\d{2}-\d{2}$/.test(normalized);
    const hasTimeZone = /(?:Z|[+-]\d{2}:\d{2})$/i.test(normalized);
    const dateValue = dateOnly
      ? `${normalized}T12:00:00+03:00`
      : `${normalized}${hasTimeZone ? "" : "+03:00"}`;
    const date = new Date(dateValue);
    if (Number.isNaN(date.getTime())) return "дата неизвестна";
    return new Intl.DateTimeFormat("ru-RU", {
      day: "numeric",
      month: "short",
      timeZone: "Europe/Moscow",
    }).format(date);
  }

  function getMoscowDateValue(value = new Date()) {
    const parts = new Intl.DateTimeFormat("en", {
      timeZone: "Europe/Moscow",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }).formatToParts(value);
    const part = (type) => parts.find((item) => item.type === type).value;
    return `${part("year")}-${part("month")}-${part("day")}`;
  }

  function setWorkDate(value = getMoscowDateValue()) {
    const input = $("work-date");
    input.max = getMoscowDateValue();
    input.value = value;
  }

  function formatCoefficientTime(value) {
    if (!value) return "время неизвестно";
    const date = new Date(value.replace(" ", "T") + "+03:00");
    if (Number.isNaN(date.getTime())) return "время неизвестно";
    return new Intl.DateTimeFormat("ru-RU", {
      hour: "2-digit",
      minute: "2-digit",
    }).format(date);
  }

  function updateShiftPreview() {
    const read = (name) => Number($(`shift-form`).elements[name].value || 0);
    const income = read("gross_income") + read("tips");
    const expenses = read("fuel_cost") + read("commission_cost")
    + read("maintenance_cost") + read("other_cost") + read("rental_cost")
    + read("insurance_cost") + read("tax_cost") + read("charging_cost")
    + read("connectivity_cost");
    const net = income - expenses;
    const known = $("shift-expenses-known").checked;
    $("shift-net-preview").textContent = known ? orderCurrency.format(net) : "Расходы не подтверждены";
    $("shift-net-preview").style.color = known ? (net >= 0 ? "var(--mint)" : "var(--red)") : "";
  }

  function renderDocumentStatuses(profile) {
    const container = $("document-status-list");
    container.replaceChildren();
    const documents = [
      ["medical_book_expiry", "Медицинская книжка"],
      ["license_expiry", "Водительское удостоверение"],
      ["osago_expiry", "ОСАГО"],
      ["inspection_expiry", "Техосмотр"],
      ["taxi_permit_expiry", "Разрешение такси"],
    ];
    const dateParts = new Intl.DateTimeFormat("en-CA", {
      timeZone: "Europe/Moscow",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }).formatToParts(new Date());
    const today = Date.UTC(
      Number(dateParts.find((part) => part.type === "year").value),
      Number(dateParts.find((part) => part.type === "month").value) - 1,
      Number(dateParts.find((part) => part.type === "day").value),
    );

    documents.forEach(([field, label]) => {
      const row = document.createElement("div");
      row.className = "document-status-item";
      const name = document.createElement("strong");
      name.textContent = label;
      const status = document.createElement("span");
      const expiry = profile[field];
      if (!expiry) {
        status.textContent = "Дата не указана";
      } else {
        const days = Math.round((Date.parse(`${expiry}T00:00:00Z`) - today) / 86400000);
        if (days < 0) {
          row.classList.add("expired");
          status.textContent = `Просрочен · ${expiry.split("-").reverse().join(".")}`;
        } else if (days === 0) {
          row.classList.add("soon");
          status.textContent = "Истекает сегодня";
        } else {
          if (days <= 7) row.classList.add("soon");
          status.textContent = `${expiry.split("-").reverse().join(".")} · ${plural(days, "день", "дня", "дней")}`;
        }
      }
      row.append(name, status);
      container.appendChild(row);
    });
  }

  const journeyChapters = {
    start: ["Старт", "Первые шаги", "✦"],
    income: ["Доход", "Знай свой доход", "◈"],
    city: ["Город", "Город в движении", "◇"],
    rhythm: ["Ритм", "Свой ритм", "◌"],
  };
  const journeyRoles = { all: "", taxi: "Такси", courier: "Курьер" };
  const journeyLabels = {
    progress: "В процессе", ready: "Можно забрать", claimed: "Знак получен", suspended: "Приостановлено",
  };
  let journeyState = null;
  let journeyRequest = 0;
  let journeyBusy = false;
  let journeyChapter = "start";
  let journeyTab = "missions";
  let journeyNearest = null;
  let journeyAnimated = null;

  function pulseEmblem(chapter) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("class", "pulse-emblem");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("viewBox", "0 0 80 80");
    svg.dataset.chapter = chapter;
    for (const ref of ["pulse-rim", "pulse-icon-" + chapter]) {
      const use = document.createElementNS(ns, "use");
      use.setAttribute("href", "#" + ref);
      svg.appendChild(use);
    }
    return svg;
  }

  $("pulse-collection").addEventListener("click", () => {
    if (!setView("gamification")) return;
    journeyTab = "collection";
    renderJourney();
    $("progress-tabs").querySelector('[aria-pressed="true"]').focus({preventScroll:true});
  });
  document.querySelector(".rewards-medal").replaceChildren(pulseEmblem("start"));
  document.querySelector(".rewards-frame-preview").replaceChildren(pulseEmblem("income"));

  function renderRewardProfile() {
    const identity = $("profile-identity");
    if (!identity) return;
    const frame = journeyState?.frame_id;
    const amber = !frame && Boolean(rewardsState?.frame_enabled);
    identity.classList.toggle("profile-amber", amber);
    if (frame) identity.dataset.journeyFrame = frame;
    else delete identity.dataset.journeyFrame;
    const mark = $("profile-rewards-mark");
    mark.hidden = !frame && !amber;
    mark.replaceChildren(pulseEmblem(frame || "income"));
    mark.setAttribute("aria-label", frame
      ? "Рамка " + journeyState.frames.find((item) => item.id === frame).title : "Рамка Янтарь");
  }

  function journeyElement(tag, content = "", className = "") {
    const element = document.createElement(tag);
    element.textContent = content;
    if (className) element.className = className;
    return element;
  }

  function journeyAction(label, action, id, primary = false) {
    const button = journeyElement("button", label, primary ? "primary-button" : "text-button");
    button.type = "button";
    button.dataset.journeyAction = action;
    button.dataset.journeyId = id;
    button.disabled = journeyBusy;
    return button;
  }

  function renderJourneyMissions(state) {
    const list = $("journey-cards");
    $("journey-city").hidden = journeyChapter !== "city";
    if (journeyChapter === "city") {
      $("journey-city-note").textContent = state.districts.length
        ? "Районы, которые ты отметил в завершённых сменах."
        : "Когда отметишь район в записи смены, здесь появится открытка.";
      $("journey-city-stamps").replaceChildren(...state.districts.map((district) =>
        journeyElement("li", "◇  " + district)));
    }
    const open = new Set([...list.querySelectorAll("details[open]")].map((item) => item.dataset.mission));
    const filter = $("journey-filter").value;
    const missions = state.missions.filter((item) => item.chapter === journeyChapter
      && (filter === "all" || item.state === filter || (filter === "claimed" && item.state === "suspended")));
    list.replaceChildren();
    if (!missions.length) list.append(journeyElement("p", "В этой главе пока нет заданий с таким статусом.", "muted"));
    for (const mission of missions) {
      const card = journeyElement("details", "", "journey-card");
      card.dataset.mission = mission.id;
      card.dataset.state = mission.state;
      card.open = open.has(mission.id);
      if (journeyAnimated === mission.id) card.classList.add("journey-earned");
      const summary = journeyElement("summary");
      const icon = pulseEmblem(mission.chapter);
      icon.setAttribute("aria-hidden", "true");
      const heading = journeyElement("div");
      const title = journeyElement("h4", mission.title);
      title.id = "journey-mission-" + mission.id;
      const status = [
        journeyRoles[mission.role], journeyLabels[mission.state],
        Math.min(mission.progress, mission.target) + " из " + mission.target,
        state.selected_id === mission.id ? "Выбрано" : "",
      ].filter(Boolean);
      heading.append(title, journeyElement("small", status.join(" · ")));
      summary.append(icon, heading);
      const bar = journeyElement("progress");
      bar.max = mission.target;
      bar.value = Math.min(mission.progress, mission.target);
      bar.setAttribute("aria-labelledby", title.id);
      card.append(summary, bar, journeyElement("p", mission.description));
      if (mission.selectable === false && mission.state === "progress") {
        card.append(journeyElement("p", "Задание доступно после добавления профиля этой роли."));
      }
      if (mission.state === "suspended") {
        card.append(journeyElement("p", "Условие сейчас выполнено не полностью. Знак вернётся после восстановления данных."));
      }
      const actions = journeyElement("div", "", "journey-actions");
      if (mission.state === "ready" && mission.selectable !== false) {
        actions.append(journeyAction("Забрать знак", "claim", mission.id, true));
      }
      if (mission.selectable !== false && (mission.state === "progress" || mission.state === "ready")) {
        const selected = state.selected_id === mission.id;
        actions.append(journeyAction(selected ? "Убрать из цели" : "Выбрать цель", "select", selected ? "default" : mission.id));
      }
      if (actions.childElementCount) card.append(actions);
      list.append(card);
    }
  }

  function renderJourneyCollection(state) {
    const frames = $("journey-frames");
    const badges = $("journey-badges");
    frames.replaceChildren();
    badges.replaceChildren();
    for (const frame of state.frames) {
      const card = journeyElement("article", "", "journey-card");
      const active = frame.id === state.frame_id;
      card.dataset.frame = frame.id;
      card.dataset.active = String(active);
      card.append(pulseEmblem(frame.chapter), journeyElement("h4", frame.title),
        journeyElement("p", active ? "Выбрана в профиле"
          : frame.unlocked ? "Доступна"
            : "Знаки главы «" + journeyChapters[frame.chapter][1] + "» · " + frame.progress + " из " + frame.required));
      if (frame.unlocked) {
        card.append(journeyAction(active ? "Снять рамку" : "Выбрать рамку", "equip", active ? "default" : frame.id));
      }
      if (!frame.unlocked) {
        const link = journeyAction("К заданиям", "chapter", frame.chapter);
        link.setAttribute("aria-label", "К заданиям · " + frame.title);
        card.append(link);
      }
      frames.append(card);
    }
    const earned = state.missions.filter((item) => item.claimed_at)
      .sort((left, right) => right.claimed_at.localeCompare(left.claimed_at));
    if (!earned.length) badges.append(journeyElement("p", "Забери первый знак в разделе «Миссии».", "muted"));
    for (const mission of earned) {
      const card = journeyElement("article", "", "journey-card");
      card.dataset.state = mission.state;
      const date = new Intl.DateTimeFormat("ru-RU", { dateStyle: "medium", timeZone: "Europe/Moscow" })
        .format(new Date(mission.claimed_at));
      card.append(pulseEmblem(mission.state === "suspended" ? "locked" : mission.chapter),
        journeyElement("h4", mission.title),
        journeyElement("p", date + " · " + journeyLabels[mission.state]));
      badges.append(card);
    }
  }

  function renderProgressTabs() {
    $("journey-hub").hidden = !["missions", "collection"].includes(journeyTab);
    $("progress-rewards").hidden = journeyTab !== "rewards";
    $("progress-levels").hidden = journeyTab !== "levels";
    $("progress-tabs").querySelectorAll("[data-journey-tab]").forEach((button) => {
      button.setAttribute("aria-pressed", String(button.dataset.journeyTab === journeyTab));
    });
  }

  function renderJourney() {
    if (!$("journey-hub")) return;
    renderProgressTabs();
    renderRewardProfile();
    const state = journeyState;
    $("pulse-collection").hidden = !state;
    $("journey-body").hidden = $("journey-level").hidden = $("journey-overview").hidden = !state;
    if (!state) return;
    const active = state.missions.filter((item) => item.state === "claimed").length;
    const collecting = journeyTab === "collection";
    $("journey-title").textContent = collecting ? "Коллекция" : "Твой маршрут";
    $("pulse-hero-art").replaceChildren(pulseEmblem(collecting ? state.frame_id || "income" : journeyChapter));
    $("pulse-profile-art").replaceChildren(pulseEmblem(state.frame_id || "start"));
    $("pulse-earned").textContent = active + " из " + state.missions.length + " · Открыть →";
    const bar = $("journey-level-progress");
    bar.max = Math.max(1, state.missions.length);
    bar.value = active;
    $("journey-level-label").textContent = "Знаки маршрута · " + active + " из " + bar.max;
    $("journey-badge-count").textContent = active ? "· " + active : "";
    const actionable = state.missions.filter((item) => item.selectable !== false
      && (item.state === "ready" || item.state === "progress"));
    journeyNearest = actionable.find((item) => item.id === state.selected_id)
      || actionable.find((item) => item.state === "ready")
      || actionable.reduce((best, item) => !best || item.progress / item.target > best.progress / best.target ? item : best, null);
    $("journey-nearest").hidden = !journeyNearest || journeyTab !== "missions";
    $("journey-week").hidden = journeyTab !== "missions";
    const ready = actionable.find((item) => item.state === "ready");
    const target = ready || journeyNearest;
    const shortcut = $("journey-overview");
    shortcut.dataset.ready = String(Boolean(ready));
    shortcut.textContent = ready ? "Знак готов · " + target.title + " ›"
      : target ? target.title + " · " + Math.min(target.progress, target.target) + "/" + target.target + " ›"
        : "Коллекция · " + active + " ›";
    shortcut.onclick = () => {
      if (!setView("gamification")) return;
      journeyTab = target ? "missions" : "collection";
      if (target) revealMission(target);
      else renderJourney();
    };
    if (journeyNearest) {
      $("journey-nearest-title").textContent = (journeyNearest.id === state.selected_id ? "Моя цель · " : "Ближайшая цель · ") + journeyNearest.title;
      $("journey-nearest-detail").textContent = journeyLabels[journeyNearest.state] + " · "
        + Math.min(journeyNearest.progress, journeyNearest.target) + " из " + journeyNearest.target;
    }
    $("journey-week-detail").textContent = state.weekly.net === null
      ? "Добавь выручку и расходы за день, чтобы увидеть итог недели. Нулевые расходы тоже можно указать."
      : "Сумма по дням с заполненным учётом: " + orderCurrency.format(state.weekly.net)
        + ". Учтено дней: " + state.weekly.days + ". Неделя по Москве.";
    $("journey-missions").hidden = journeyTab !== "missions";
    $("journey-collection").hidden = journeyTab !== "collection";
    if (journeyTab === "collection") {
      renderJourneyCollection(state);
      return;
    }
    if (journeyTab !== "missions") return;
    const chapterButtons = $("journey-chapters");
    chapterButtons.replaceChildren();
    for (const [chapter, [label, full]] of Object.entries(journeyChapters)) {
      const chapterStates = state.missions.filter((item) => item.chapter === chapter);
      const completed = chapterStates.filter((item) => item.state === "claimed").length;
      const button = journeyAction("", "chapter", chapter);
      button.className = "";
      button.setAttribute("aria-label", full + ", " + completed + " из " + chapterStates.length);
      button.setAttribute("aria-pressed", String(chapter === journeyChapter));
      const icon = pulseEmblem(chapter);
      icon.setAttribute("aria-hidden", "true");
      button.append(icon, journeyElement("span", label), journeyElement("small", completed + "/" + chapterStates.length));
      chapterButtons.append(button);
    }
    renderJourneyMissions(state);
  }

  async function loadJourney() {
    if (journeyBusy || !$("journey-hub")) return;
    const status = $("journey-status");
    $("journey-retry").hidden = true;
    if (!hasTelegramAuth) {
      status.textContent = "Открой MOVENTA в Telegram, чтобы увидеть маршрут.";
      return;
    }
    const number = ++journeyRequest;
    try {
      const state = await (await api("/api/rewards/journey")).json();
      if (number !== journeyRequest) return;
      journeyState = state;
      renderJourney();
      status.textContent = "";
    } catch {
      if (number !== journeyRequest) return;
      journeyState = null;
      renderJourney();
      status.textContent = "Маршрут пока недоступен.";
      $("journey-retry").hidden = false;
    }
  }

  async function changeJourney(action, id) {
    if (journeyBusy || rewardsBusy || !journeyState) return;
    journeyBusy = true;
    ++rewardsRequest;
    const number = ++journeyRequest;
    const status = $("journey-status");
    const deadline = new AbortController();
    const timeout = window.setTimeout(() => deadline.abort(), 15000);
    renderJourney();
    status.textContent = "Сохраняем…";
    try {
      const state = await (await api("/api/rewards/journey/" + action, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id }), signal: deadline.signal,
      })).json();
      if (number !== journeyRequest) return;
      journeyState = state;
      if (action === "equip" && state.frame_id && rewardsState) {
        rewardsState = { ...rewardsState, frame_enabled: false };
        renderRewards();
      }
      journeyAnimated = action === "claim" ? id : null;
      status.textContent = { select: "Цель обновлена.", claim: "Знак добавлен в коллекцию.", equip: "Оформление обновлено." }[action];
    } catch (error) {
      if (number !== journeyRequest) return;
      journeyBusy = false;
      await loadJourney();
      status.textContent = error.status === 409 ? "Условия изменились. Проверь прогресс."
        : "Не удалось подтвердить действие. Обнови маршрут.";
      if ($("journey-retry")) $("journey-retry").hidden = false;
    } finally {
      window.clearTimeout(timeout);
      journeyBusy = false;
      renderJourney();
      journeyAnimated = null;
      if (shell.dataset.activeView === "gamification") {
        const card = [...($("journey-cards")?.children || [])].find((item) => item.dataset.mission === id);
        const target = journeyTab === "collection" ? $("journey-frames").querySelector('[data-active="true"] button')
          : journeyTab === "missions" ? card?.querySelector("summary") : null;
        (target || $("progress-tabs").querySelector('[aria-pressed="true"]'))?.focus({ preventScroll: true });
      }
    }
  }

  $("journey-status").tabIndex = -1;
  $("progress-tabs").addEventListener("click", (event) => {
    const tab = event.target.closest("[data-journey-tab]");
    if (!tab) return;
    journeyTab = tab.dataset.journeyTab;
    renderJourney();
  });
  $("journey-hub").addEventListener("click", (event) => {
    const button = event.target.closest("[data-journey-action]");
    if (!button) return;
    const { journeyAction: action, journeyId: id } = button.dataset;
    if (action === "chapter") {
      if (journeyTab === "collection") $("journey-filter").value = "all";
      journeyTab = "missions";
      journeyChapter = id;
      renderJourney();
      $("journey-chapters").querySelector('[aria-pressed="true"]')?.focus();
    } else changeJourney(action, id);
  });
  $("journey-filter").addEventListener("change", renderJourney);
  $("journey-retry").addEventListener("click", loadJourney);
  $("journey-find").addEventListener("click", () => revealMission(journeyNearest));
  function revealMission(mission) {
    if (!mission) return;
    const { id, chapter } = mission;
    journeyTab = "missions";
    journeyChapter = chapter;
    $("journey-filter").value = "all";
    renderJourney();
    const card = [...$("journey-cards").children].find((item) => item.dataset.mission === id);
    if (card) {
      card.open = true;
      card.querySelector("summary").focus();
      card.scrollIntoView({ block: "center" });
    }
  }

  let rewardsState = null;
  let rewardsRequest = 0;
  let rewardsBusy = false;

  function renderRewards() {
    if (!$("rewards-title")) return;
    const state = rewardsState;
    const claim = $("rewards-claim");
    const prize = $("rewards-prize-action");
    const overview = $("rewards-overview");
    const frameEnabled = Boolean(state?.frame_enabled);
    renderRewardProfile();
    claim.hidden = !state || Boolean(state.claimed_at) || state.count < state.target;
    claim.disabled = rewardsBusy;
    for (const id of ["rewards-progress-box", "rewards-history", "rewards-prize", "rewards-overview"]) {
      $(id).hidden = !state;
    }
    const format = (number) => number.toLocaleString("ru-RU");
    $("rewards-balance").textContent = state ? format(state.balance) : "—";
    if (!state) return;

    const bar = $("rewards-progress");
    const count = Math.min(state.count, state.target);
    const canClaim = !state.claimed_at && count === state.target;
    const progress = count + " из " + state.target;
    bar.max = state.target;
    bar.value = count;
    $("rewards-count").textContent = progress;
    $("rewards-award").textContent = "+" + format(state.award) + " баллов";
    $("rewards-state").textContent = state.suspended ? "Приостановлено"
      : state.claimed_at ? "Получено" : canClaim ? "Можно забрать" : "В процессе";
    overview.textContent = state.suspended ? "Награда приостановлена · " + progress
      : canClaim ? "Награды · можно забрать баллы"
        : state.claimed_at ? "Награды · " + format(state.balance) + " баллов" : "Награды · " + progress;

    const prizeLabel = $("rewards-prize-state");
    prizeLabel.textContent = state.suspended ? "Вернётся при 15 учтённых заказах"
      : state.redeemed_at ? (frameEnabled ? "Активна в профиле" : "В коллекции")
        : "Оформление профиля · " + format(state.price) + " баллов";
    prize.textContent = state.redeemed_at ? (frameEnabled ? "Выключить рамку" : "Включить рамку")
      : "Активировать за " + format(state.price) + " баллов";
    prize.disabled = rewardsBusy || state.suspended || (!state.redeemed_at && state.balance < state.price);

    const history = $("rewards-history-list");
    history.replaceChildren();
    for (const [date, text] of [
      [state.redeemed_at, "−" + format(state.price) + " · Рамка «Янтарь»"],
      [state.claimed_at, "+" + format(state.award) + " · 15 учтённых заказов"],
    ]) {
      if (!date) continue;
      const item = document.createElement("li");
      const time = document.createElement("time");
      time.dateTime = date;
      time.textContent = new Intl.DateTimeFormat("ru-RU", {
        dateStyle: "medium", timeZone: "Europe/Moscow",
      }).format(new Date(date));
      item.textContent = text;
      item.append(time);
      history.append(item);
    }
    history.hidden = !history.childElementCount;
    $("rewards-history-empty").hidden = !history.hidden;
  }

  async function loadRewards() {
    if (rewardsBusy || !$("rewards-title")) return;
    const request = ++rewardsRequest;
    const message = $("rewards-message");
    const retry = $("rewards-retry");
    retry.hidden = true;
    if (!hasTelegramAuth) {
      message.textContent = "Открой MOVENTA в Telegram, чтобы увидеть награды.";
      return;
    }
    try {
      const state = await (await api("/api/rewards")).json();
      if (request !== rewardsRequest) return;
      rewardsState = state;
      renderRewards();
      message.textContent = "";
    } catch (error) {
      if (request !== rewardsRequest) return;
      rewardsState = null;
      renderRewards();
      message.textContent = "Не удалось загрузить награды.";
      retry.hidden = false;
    }
  }

  async function changeReward(action, payload = {}) {
    if (!rewardsState || rewardsBusy || journeyBusy) return;
    rewardsBusy = true;
    ++journeyRequest;
    const request = ++rewardsRequest;
    const message = $("rewards-message");
    const focused = document.activeElement;
    renderRewards();
    message.textContent = "Сохраняем…";
    const timer = new AbortController();
    const timeout = window.setTimeout(() => timer.abort(), 15000);
    try {
      const response = await api("/api/rewards/" + action, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload), signal: timer.signal,
      });
      const state = await response.json();
      if (request !== rewardsRequest) return;
      const activated = state.frame_enabled && (action === "frame" || (action === "redeem" && !rewardsState.redeemed_at));
      rewardsState = state;
      if (activated && journeyState) {
        journeyState = { ...journeyState, frame_id: null };
        renderJourney();
      }
      message.textContent = action === "claim" ? "Баллы получены."
        : action === "redeem" && state.frame_enabled ? "Рамка добавлена и включена в профиле."
          : "Оформление обновлено.";
    } catch (error) {
      if (request !== rewardsRequest) return;
      rewardsBusy = false;
      await loadRewards();
      if (!$("rewards-retry")) return;
      message.textContent = error.status === 409 ? "Состояние изменилось. Проверь прогресс и попробуй ещё раз."
        : "Не удалось подтвердить действие. Обнови награды и проверь результат.";
      $("rewards-retry").hidden = false;
    } finally {
      window.clearTimeout(timeout);
      rewardsBusy = false;
      renderRewards();
      if (focused?.hidden && shell.dataset.activeView === "gamification") {
        $("rewards-title").focus();
      }
    }
  }

  $("rewards-retry").addEventListener("click", loadRewards);
  $("rewards-claim").addEventListener("click", () => changeReward("claim"));
  $("rewards-prize-action").addEventListener("click", () => {
    if (!rewardsState) return;
    if (rewardsState.redeemed_at) changeReward("frame", { enabled: !rewardsState.frame_enabled });
    else changeReward("redeem");
  });

  async function loadGamification() {
    if (!hasTelegramAuth) return;
    const response = await api("/api/gamification");
    const data = await response.json();

    const level = $("gamification-level");
    const xp = $("gamification-xp");
    const progress = $("gamification-progress");
    const progressLabel = $("gamification-progress-label");
    const streak = $("gamification-streak");
    const nextLabel = $("gamification-next-label");
    const levelNumber = $("gamification-level-number");
    const progressValue = Math.max(0, Math.min(100, Number(data.progress_to_next) || 0));

    if (level) level.textContent = data.level_title || "Новичок";
    if (xp) xp.textContent = Number(data.xp || 0).toLocaleString("ru-RU");
    if (progress) progress.style.width = progressValue + "%";
    if (progressLabel) progressLabel.textContent = progressValue + "%";
    if (levelNumber) levelNumber.textContent = String(data.level || 1).padStart(2, "0");
    if (nextLabel) {
      nextLabel.textContent = data.next_level_xp
        ? "Осталось " + Math.max(0, data.next_level_xp - data.xp) + " XP"
        : "Максимальный уровень";
    }
    if (streak) {
      streak.textContent = "Серия " + (data.current_streak || 0) + " дн.";
      $("pulse-record").textContent = "Рекорд " + (data.longest_streak || 0) + " дн.";
    }

    const overviewLevel = $("overview-gamification-level");
    const overviewXp = $("overview-gamification-xp");
    const overviewProgress = $("overview-gamification-progress");
    const overviewNext = $("overview-gamification-next");
    if (overviewLevel) overviewLevel.textContent = data.level_title || "Новичок";
    if (overviewXp) overviewXp.textContent = (data.xp || 0) + " XP";
    if (overviewProgress) overviewProgress.style.width = progressValue + "%";
    if (overviewNext) overviewNext.textContent = data.next_level_xp ? "Осталось " + Math.max(0, data.next_level_xp - data.xp) + " XP" : "Максимальный уровень";

    const tasks = (data.tasks || []).filter((item) =>
      item.work_type === "all" || item.work_type === workType
    );
    const taskContainer = $("gamification-tasks");
    if (taskContainer) {
      taskContainer.replaceChildren();
      const completedTasks = tasks.filter((item) => item.completed).length;
      const focus = $("gamification-focus");
      if (focus) focus.textContent = completedTasks + " / " + tasks.length;
      const taskCount = $("gamification-tasks-count");
      if (taskCount) taskCount.textContent = completedTasks + " / " + tasks.length;
      tasks.forEach((item) => {
        const card = document.createElement("article");
        card.className = "game-task-card" + (item.completed ? " is-complete" : "");
        const icon = document.createElement("span");
        icon.className = "game-task-card-icon";
        icon.replaceChildren(pulseEmblem(item.completed ? "income" : "start"));
        const body = document.createElement("div");
        body.className = "game-task-card-body";
        const title = document.createElement("strong");
        title.textContent = item.title;
        const meta = document.createElement("span");
        meta.textContent = item.completed
          ? "Выполнено"
          : (item.progress || 0) + " из " + item.target_count;
        const track = document.createElement("div");
        track.className = "game-mini-track";
        const fill = document.createElement("span");
        fill.style.width = Math.min(100, ((Number(item.progress) || 0) / Math.max(1, Number(item.target_count) || 1)) * 100) + "%";
        track.appendChild(fill);
        body.append(title, meta, track);
        const reward = document.createElement("b");
        reward.className = "game-reward";
        reward.textContent = "+" + (item.xp_reward || 0) + " XP";
        card.append(icon, body, reward);
        taskContainer.appendChild(card);
      });
      if (!tasks.length) {
        taskContainer.innerHTML = '<p class="game-empty">Задания появятся после первой смены.</p>';
      }
    }

    const achievements = data.achievements || [];
    const achievementContainer = $("gamification-achievements");
    if (achievementContainer) {
      achievementContainer.replaceChildren();
      const unlocked = achievements.filter((item) => item.unlocked).length;
      const achievementCount = $("gamification-achievements-count");
      if (achievementCount) achievementCount.textContent = unlocked + " / " + achievements.length;
      achievements.filter((item) => item.unlocked || !item.hidden).forEach((item) => {
        const card = document.createElement("article");
        card.className = "game-achievement-card" + (item.unlocked ? " is-unlocked" : "");
        const icon = document.createElement("span");
        icon.className = "game-achievement-icon";
        icon.replaceChildren(pulseEmblem(item.unlocked ? "income" : "locked"));
        const title = document.createElement("strong");
        title.textContent = item.title;
        const status = document.createElement("span");
        status.textContent = item.unlocked
          ? "+" + (item.xp_reward || 0) + " XP"
          : (item.progress || 0) + " / " + item.target_count;
        card.append(icon, title, status);
        achievementContainer.appendChild(card);
      });
      if (!achievementContainer.children.length) {
        achievementContainer.innerHTML = '<p class="game-empty">Первое достижение появится после первой активности.</p>';
      }
    }
  }

  async function loadPartnerProfile(number = ++sectionRequest) {
    if (!hasTelegramAuth) return;
    try {
      const response = await api("/api/partner/dashboard");
      const dashboard = await response.json();
      if (number !== sectionRequest || !sections.partner) return;
      $("partner-profile-card").hidden = false;
      updateProfilePrivileges();
      $("partner-profile-info").textContent =
        `Доступно: ${currency.format(dashboard.available_balance_kopeks / 100)} · На проверке: ${currency.format(dashboard.pending_balance_kopeks / 100)} · Запрошено: ${currency.format(dashboard.processing_balance_kopeks / 100)}`;
      const activePayout = dashboard.payout_requests.find(
        (payout) => payout.status === "processing",
      );
      const lastPayout = dashboard.payout_requests[0];
      let payoutStatus = "";
      if (activePayout) {
        payoutStatus = `Запрос №${activePayout.id} на ${currency.format(activePayout.amount_kopeks / 100)} ожидает решения администратора.`;
      } else if (lastPayout && lastPayout.status === "paid") {
        payoutStatus = "Последний запрос отмечен как оплаченный.";
      } else if (lastPayout && lastPayout.status === "rejected") {
        payoutStatus = "Последний запрос отклонён; сумма снова доступна для заявки.";
      }
      $("partner-payout-status").textContent = payoutStatus;
      $("partner-payout-request").disabled =
        dashboard.available_balance_kopeks <= 0 || Boolean(activePayout);
      const container = $("partner-profile-codes");
      container.replaceChildren();
      dashboard.promo_codes.forEach((promo) => {
        const row = document.createElement("p");
        row.className = "small-label";
        row.textContent = `${promo.code} · скидка ${promo.discount_percent}%`;
        container.appendChild(row);
      });
    } catch (error) {
      if (number !== sectionRequest) return;
      $("partner-profile-card").hidden = true;
      if (error.status !== 403) throw error;
      sections.partner = false;
      updateProfilePrivileges();
    }
  }

  function updateTransportFields() {
    // Keep existing values accessible even when the user switches to walking.
    const onFoot = $("vehicle-type").value === "foot";
    for (const id of ["fuel-type", "vehicle-make", "vehicle-model", "vehicle-year"]) {
      const field = $(id);
      field.closest(".field").hidden = onFoot && !field.value && !field.validity.badInput;
    }
  }
  $("vehicle-type").addEventListener("change", updateTransportFields);

  async function loadProfile(selectedWorkType = null) {
    const query = selectedWorkType
      ? `?${new URLSearchParams({ work_type: selectedWorkType })}`
      : "";
    const profile = await (await api(`/api/profile${query}`)).json();
    currentSubscription = profile.subscription;
    renderProfileSubscription(currentSubscription);
    const form = $("profile-form");
    const profileFields = [
      "work_type", "vehicle_type", "vehicle_make", "vehicle_model", "city", "vehicle_year",
      "fuel_type", "base_bonus_level", "weekly_income_goal", "medical_book_expiry", "license_expiry",
      "osago_expiry", "inspection_expiry", "taxi_permit_expiry",
    ];
    profileFields.forEach((field) => {
      form.elements[field].value = profile[field] ?? "";
    });
    updateTransportFields();
    form.elements.reminders_enabled.checked = profile.reminders_enabled;
    const notificationForm = $("notification-form");
    const notifications = profile.notifications || {};
    [
      "demand_changes", "promising_areas", "weather_changes", "city_events",
      "traffic_events", "personal_recommendations", "financial_reminders",
    ].forEach((field) => {
      const input = notificationForm.elements[field];
      // Отключённые пункты («скоро») всегда сохраняются как выключенные
      input.checked = input.disabled ? false : Boolean(notifications[field]);
    });
    watchedDistricts = Array.isArray(notifications.watched_districts)
      ? notifications.watched_districts
      : [];
    notificationForm.elements.work_start.value = notifications.work_start || "";
    notificationForm.elements.work_end.value = notifications.work_end || "";
    populateCourierDistrictChoices();
    workType = profile.work_type;
    availableWorkTypes = profile.directions || [];
    updateWorkTypeButtons();
    const fullName = profile.preferred_name
      || [profile.first_name, profile.last_name].filter(Boolean).join(" ")
      || "Водитель";
    $("profile-name").textContent = fullName;
    $("pulse-name").hidden = !profile.preferred_name;
    $("pulse-name").textContent = profile.preferred_name ? "Привет, " + profile.preferred_name : "";
    $("profile-avatar").textContent = Array.from(fullName.trim())[0] || "В";
    renderDocumentStatuses(profile);
    sections = profile.sections || {};
    updateProfilePrivileges();
    if (profile.onboarding_complete && currentSubscription?.active) loadGamification().catch(showError);
    return profile;
  }

  const orderHistoryLimits = new Map();
  let showMissingPickup = false;

  function isMissingPickup(order) {
    return order.source === "telegram_screenshot" && order.verification_status === "confirmed"
      && order.work_type === "courier" && !(order.pickup_district || order.courier_demand?.district);
  }

  const clearWord = $("clear-orders-word");
  const clearSubmit = $("clear-orders-submit");
  const clearReview = $("clear-orders-review");
  const clearStatus = $("clear-orders-status");
  let clearVersion = null;
  function resetClearOrders() {
    clearVersion = null;
    clearWord.value = "";
    clearSubmit.disabled = true;
    $("clear-orders-confirm").hidden = true;
  }
  $("clear-orders").addEventListener("toggle", () => {
    if (!$("clear-orders").open) {
      resetClearOrders();
      clearStatus.textContent = "";
    }
  });
  clearReview.onclick = async () => {
    resetClearOrders();
    clearReview.disabled = true;
    clearStatus.textContent = "Проверяем историю…";
    try {
      const info = await (await api("/api/orders/clear")).json();
      if (!$("clear-orders").open) return;
      clearVersion = info.version;
      clearStatus.textContent = "Все направления · заказов: " + info.orders + " · черновиков в базе: " + info.drafts;
      $("clear-orders-confirm").hidden = false;
      clearWord.focus();
    } catch (error) {
      clearStatus.textContent = error.message;
    } finally {
      clearReview.disabled = false;
    }
  };
  clearWord.oninput = () => {
    clearSubmit.disabled = !clearVersion || clearWord.value !== "УДАЛИТЬ";
  };
  clearSubmit.onclick = async () => {
    if (!clearVersion || clearWord.value !== "УДАЛИТЬ") return;
    const body = JSON.stringify({confirm: clearWord.value, version: clearVersion});
    resetClearOrders();
    clearReview.disabled = true;
    clearStatus.textContent = "Удаляем…";
    try {
      await api("/api/orders/clear", {method:"POST", headers:{"Content-Type":"application/json"}, body});
      window.location.reload();
    } catch (error) {
      clearReview.disabled = false;
      clearStatus.textContent = error.status === 409 ? "История изменилась. Проверь количество ещё раз."
        : "Не удалось подтвердить удаление. Проверь историю заново.";
    }
  };

  $("orderlist-missing-pickup").addEventListener("click", () => {
    showMissingPickup = !showMissingPickup;
    loadScreenshotOrders();
  });

  $("orders-review").addEventListener("click", () => {
    reviewOrders = !reviewOrders;
    loadScreenshotOrders();
  });

  async function loadScreenshotOrders() {
    const request = ++ordersRequest;
    const container = $("screenshot-orders-list");
    if (!container) return;
    if (!hasTelegramAuth) {
      container.innerHTML = '<p class="empty-note">Заказы появятся после открытия через Telegram.</p>';
      return;
    }
    const pickupOnly = shell.dataset.activeView === "orderlist" && showMissingPickup;
    const toggle = $("orderlist-missing-pickup");
    toggle.setAttribute("aria-pressed", String(pickupOnly));
    toggle.textContent = pickupOnly ? "Показать все заказы" : "Курьерские заказы без района";
    const selectedPeriod = period;
    const review = shell.dataset.activeView === "diary" && reviewOrders;
    const filter = $("orders-review");
    filter.hidden = shell.dataset.activeView !== "diary";
    filter.setAttribute("aria-pressed", String(review));
    filter.textContent = review ? "Сбросить фильтр" : "Нужно уточнить";
    const query = new URLSearchParams({ work_type: pickupOnly ? "courier" : workType, limit: "500", include_cancelled: "1" });
    if (!pickupOnly) query.set("period", selectedPeriod);
    if (review) query.set("review", "1");
    container.innerHTML = '<p class="loading">Загружаем заказы…</p>';
    try {
      const response = await api("/api/orders?" + query);
      const data = await response.json();
      if (request !== ordersRequest) return;
      const orders = pickupOnly ? data.orders.filter(isMissingPickup) : data.orders;
      container.replaceChildren();
      if (!orders.length) {
        const empty = document.createElement("p");
        empty.className = "empty-note";
        empty.textContent = review ? "Нет заказов для сверки или уточнения расходов за этот период. Сбрось фильтр, чтобы посмотреть все записи."
          : pickupOnly ? "В загруженной истории нет курьерских заказов без района."
          : "За выбранный период заказов нет. Запиши выполненный заказ вручную, и он появится в истории за дату заказа.";
        container.appendChild(empty);
        return;
      }
      function makeOrderRow(order) {
        const row = document.createElement("button");
        row.type = "button";
        row.className = "shift-row order-row";
        const info = document.createElement("div");
        info.className = "shift-info";
        const title = document.createElement("p");
        title.className = "shift-title";
        title.textContent = order.source === "manual" ? "Ручная запись заказа" : "Заказ из скриншота";
        const subtitle = document.createElement("p");
        subtitle.className = "shift-subtitle";
        const parts = [];
        const orderDateTime = order.completed_at || order.started_at || order.work_date;
        if (orderDateTime) parts.push(orderDateTime.slice(0, 16).replace(" ", " · "));
        if (order.work_date_source === "upload") parts.push("дата загрузки");
        if (order.verification_status === "cancelled") parts.unshift("отменён");
        if (order.accounting_status === "needs_reconciliation") parts.push("уточни учёт");
        if (order.accounting_status === "included") parts.push("в выручке смены");
        if (order.duration_minutes != null) {
          parts.push(`${order.duration_minutes} мин на заказ`);
        }
        if (order.pickup_district) parts.push(order.pickup_district);
        if (order.accounting_status === "counted" && order.verification_status === "confirmed"
            && order.cash_cost_kopeks == null) parts.push("уточни расходы");
        if (order.distance_km != null) parts.push(`${order.distance_km} км`);
        if (order.weight_kg != null) parts.push(`${order.weight_kg} кг`);
        subtitle.textContent = parts.join(" · ") || "Данные сохранены";
        info.append(title, subtitle);
        const money = document.createElement("div");
        money.className = "shift-money";
        const net = document.createElement("strong");
        net.className = order.verification_status === "cancelled" ? "shift-net voided" : "shift-net";
        net.textContent = orderCurrency.format(order.gross_payment_amount_kopeks / 100);
        money.append(net);
        if (order.verification_status === "confirmed" && Number.isSafeInteger(order.cash_cost_kopeks)) {
          const earned = document.createElement("span");
          const amount = order.gross_payment_amount_kopeks - order.cash_cost_kopeks;
          earned.className = "order-earned " + (amount < 0 ? "negative" : "positive");
          earned.textContent = "Чистыми " + orderCurrency.format(amount / 100);
          money.append(earned);
        }
        row.append(info, money);
        row.addEventListener("click", () => showOrderDetail(order).catch(showError));
        return row;
      }
      const key = pickupOnly ? "courier:missing-pickup" : workType + ":" + selectedPeriod + ":" + review;
      const size = 12;
      let shown = Math.min(orders.length, orderHistoryLimits.get(key) || size);
      container.append(...orders.slice(0, shown).map(makeOrderRow));
      if (shown < orders.length) {
        const more = document.createElement("button");
        more.type = "button";
        more.className = "text-button compact-more";
        function labelMore() {
          more.textContent = "Показать ещё · " + shown + " из " + orders.length;
        }
        labelMore();
        more.addEventListener("click", () => {
          const next = orders.slice(shown, shown + size).map(makeOrderRow);
          more.before(...next);
          shown += next.length;
          orderHistoryLimits.set(key, shown);
          if (shown === orders.length) more.remove();
          else labelMore();
          next[0]?.focus();
        });
        container.append(more);
      }
    } catch (error) {
      if (request !== ordersRequest) return;
      container.replaceChildren();
      const empty = document.createElement("p");
      empty.className = "empty-note";
      empty.textContent = "Не удалось загрузить заказы.";
      const retry = document.createElement("button");
      retry.className = "secondary";
      retry.type = "button";
      retry.textContent = "Загрузить снова";
      retry.addEventListener("click", loadScreenshotOrders);
      container.append(empty, retry);
    }
  }

  async function loadDiaryGoals() {
    const request = ++goalsRequest;
    if (!hasTelegramAuth) return [];
    const response = await api(`/api/goals?${new URLSearchParams({ work_type: workType })}`);
    const data = await response.json();
    if (request !== goalsRequest) return [];
    const container = $("diary-goals");
    container.replaceChildren();
    const periodLabels = { day: "День", week: "Неделя", month: "Месяц" };
    const metricLabels = {
      net_profit: "Чистая прибыль",
      gross_income: "Выручка",
      orders: workType === "taxi" ? "Поездки" : "Доставки",
      shifts: "Смены",
    };
    if (!data.goals.length) {
      container.innerHTML = '<p class="empty-note">Цели пока не заданы.</p>';
      return [];
    }
    data.goals.forEach((goal) => {
      const row = document.createElement("article");
      row.className = "shift-row";
      const info = document.createElement("div");
      info.className = "shift-info";
      const title = document.createElement("strong");
      title.className = "shift-title";
      title.textContent = `${periodLabels[goal.period_type]} · ${metricLabels[goal.metric_type]}`;
      const subtitle = document.createElement("span");
      subtitle.className = "shift-subtitle";
      const unit = ["net_profit", "gross_income"].includes(goal.metric_type) ? " ₽" : "";
      subtitle.textContent = goal.metric_type === "net_profit" && goal.progress_incomplete
        ? `Цель: ${goal.target_value}${unit}. Уточни расходы и сверку заказов, чтобы увидеть прогресс.`
        : `${goal.current_value}${unit} из ${goal.target_value}${unit} · ${goal.progress_percent}%`
          + (goal.progress_incomplete ? " · часть данных требует уточнения" : "");
      info.append(title, subtitle);
      const action = document.createElement("button");
      action.type = "button";
      action.className = "text-button danger-button";
      action.textContent = "Удалить";
      action.addEventListener("click", async () => {
        try {
          await api("/api/goals/deactivate", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              work_type: workType,
              period_type: goal.period_type,
              metric_type: goal.metric_type,
            }),
          });
          await loadDiaryGoals();
        } catch (error) {
          showError(error);
        }
      });
      row.append(info, action);
      container.appendChild(row);
    });
    return data.goals;
  }

  async function loadNews() {
    const params = new URLSearchParams({ kind: newsKind });
    if (workType) params.set("work_type", workType);
    if (newsCategory) params.set("category", newsCategory);
    const list = $("news-list");
    list.setAttribute("aria-busy", "true");
    list.replaceChildren();
    const loading = document.createElement("p");
    loading.className = "loading";
    loading.textContent = "Загружаем новости…";
    list.appendChild(loading);

    let data;
    try {
      const response = await api(`/api/news?${params}`);
      data = await response.json();
    } catch (error) {
      list.replaceChildren();
      list.setAttribute("aria-busy", "false");
      const state = document.createElement("div");
      state.className = "news-load-error";
      const message = document.createElement("p");
      message.className = "empty-note";
      message.textContent = "Не удалось загрузить публикации.";
      const retry = document.createElement("button");
      retry.className = "text-button";
      retry.type = "button";
      retry.textContent = "Повторить";
      retry.addEventListener("click", () => loadNews().catch(showError));
      state.append(message, retry);
      list.appendChild(state);
      throw error;
    }

    const filter = $("news-category-filter");
    filter.replaceChildren();
    $("news-submit-category").replaceChildren();
    const allButton = document.createElement("button");
    allButton.type = "button";
    allButton.className = `horizon-button${newsCategory === "" ? " active" : ""}`;
    allButton.textContent = "Все";
    allButton.addEventListener("click", () => {
      newsCategory = "";
      loadNews().catch(showError);
    });
    filter.appendChild(allButton);
    data.categories.forEach((category) => {
      if (category.audience !== "all" && category.audience !== workType) return;
      const button = document.createElement("button");
      button.type = "button";
      button.className = `horizon-button${newsCategory === category.slug ? " active" : ""}`;
      button.textContent = category.title;
      button.addEventListener("click", () => {
        newsCategory = category.slug;
        loadNews().catch(showError);
      });
      filter.appendChild(button);
      const option = new Option(category.title, category.slug);
      $("news-submit-category").append(option);
    });
    list.replaceChildren();
    list.setAttribute("aria-busy", "false");
    if (!data.posts.length) {
      list.innerHTML = '<p class="empty-note">По этому фильтру публикаций пока нет.</p>';
      return;
    }
    data.posts.forEach((post) => {
      const card = document.createElement("article");
      card.className = "section-block";
      const heading = document.createElement("p");
      heading.className = "eyebrow";
      heading.textContent = newsKind === "update"
        ? "ОБНОВЛЕНИЕ MOVENTA"
        : (post.category_slug || "НОВОСТЬ").toUpperCase();
      const title = document.createElement("strong");
      title.textContent = post.title;
      const summary = document.createElement("p");
      summary.className = "forecast-note";
      summary.textContent = post.summary;
      const meta = document.createElement("p");
      meta.className = "small-label";
      const date = post.published_at
        ? post.published_at.split(" ")[0].split("-").reverse().join(".")
        : "";
      meta.textContent = [date, post.source_name].filter(Boolean).join(" · ");
      card.append(heading, title, summary, meta);
      const image = createNewsImage(post.image_url, post.title);
      if (image) card.insertBefore(image, title);
      if (post.body && post.body !== post.summary) {
        const body = document.createElement("p");
        body.className = "news-body";
        body.textContent = post.body;
        card.appendChild(body);
      }
      if (post.source_url) {
        const safeSourceUrl = getSafeWebUrl(post.source_url);
        if (safeSourceUrl) {
          const link = document.createElement("a");
          link.className = "text-button";
          link.href = safeSourceUrl;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          link.textContent = "Источник";
          card.appendChild(link);
        }
      }
      list.appendChild(card);
    });
  }

  function getSafeWebUrl(value) {
    try {
      const url = new URL(value);
      return ["http:", "https:"].includes(url.protocol) ? url.href : "";
    } catch (error) {
      return "";
    }
  }

  function createNewsImage(imageUrl, alt) {
    const safeImageUrl = getSafeWebUrl(imageUrl);
    if (!safeImageUrl || !safeImageUrl.startsWith("https://")) return null;
    const image = document.createElement("img");
    image.className = "news-image";
    image.src = safeImageUrl;
    image.alt = alt;
    image.loading = "lazy";
    image.referrerPolicy = "no-referrer";
    return image;
  }

  function parseMoscowDateTime(value) {
    if (!value) return NaN;
    return Date.parse(`${value.replace(" ", "T")}+03:00`);
  }

  function formatElapsedTime(totalSeconds) {
    const seconds = Math.max(0, Math.floor(totalSeconds));
    const hours = String(Math.floor(seconds / 3600)).padStart(2, "0");
    const minutes = String(Math.floor(seconds % 3600 / 60)).padStart(2, "0");
    const remainder = String(seconds % 60).padStart(2, "0");
    return `${hours}:${minutes}:${remainder}`;
  }

  function getActiveShiftDurations(shift, now = Date.now()) {
    const startedAt = parseMoscowDateTime(shift.started_at);
    const pausedAt = parseMoscowDateTime(shift.paused_at);
    const pausedNow = shift.status === "paused" && Number.isFinite(pausedAt);
    const elapsedUntil = pausedNow ? pausedAt : now;
    let pausedSeconds = Math.max(0, Number(shift.paused_seconds) || 0);
    if (pausedNow) {
      pausedSeconds += Math.max(0, Math.floor((now - pausedAt) / 1000));
    }
    const elapsedSeconds = Number.isFinite(startedAt)
      ? Math.max(0, Math.floor((elapsedUntil - startedAt) / 1000))
      : 0;
    return {
      activeSeconds: Math.max(
        0,
        elapsedSeconds - (Number(shift.paused_seconds) || 0),
      ),
      pausedSeconds,
    };
  }

  function updateActiveShiftTimer() {
    if (!activeShift) return;
    const durations = getActiveShiftDurations(activeShift);
    const activeTime = formatElapsedTime(durations.activeSeconds);
    const pausedTime = formatElapsedTime(durations.pausedSeconds);
    $("active-shift-elapsed").textContent = activeTime;
    $("active-shift-paused-duration").textContent = pausedTime;
    $("active-shift-timer").classList.toggle(
      "is-paused",
      activeShift.status === "paused",
    );
    $("active-shift-card").classList.toggle(
      "is-paused",
      activeShift.status === "paused",
    );
    const hoursInput = $("shift-form").elements.hours_worked;
    if (hoursInput.readOnly && activeShift?.id === completingActiveShiftId && editingShiftId === null) {
      hoursInput.value = (durations.activeSeconds / 3600).toFixed(2);
    }
  }

  function syncActiveShiftTimer() {
    if (activeShiftTimerId !== null) {
      window.clearInterval(activeShiftTimerId);
      activeShiftTimerId = null;
    }
    if (!activeShift) return;
    updateActiveShiftTimer();
    activeShiftTimerId = window.setInterval(updateActiveShiftTimer, 1000);
  }

  function syncShiftHoursInput() {
    const hoursInput = $("shift-form").elements.hours_worked;
    const timerControlsHours = completingActiveShiftId !== null && editingShiftId === null;
    $("shift-mode-note").textContent = timerControlsHours
      ? "Эта запись завершит смену по таймеру."
      : editingShiftId !== null ? "Исправление сохранённой смены."
      : activeShift ? "Ручная запись. Текущий таймер продолжит работу." : "Ручная запись смены.";
    hoursInput.readOnly = timerControlsHours;
    $("hours-input-hint").textContent =
      timerControlsHours
        ? "Длительность заполнится по таймеру; паузы не входят в рабочее время."
        : "Без часов не посчитать доход в час.";
    if (timerControlsHours && activeShift?.id === completingActiveShiftId) updateActiveShiftTimer();
  }

  async function loadActiveShift() {
    if (!hasTelegramAuth) return null;
    const request = ++activeShiftRequest;
    const role = workType;
    const response = await api(`/api/shifts/active?${new URLSearchParams({ work_type: workType })}`);
    const data = await response.json();
    if (request !== activeShiftRequest || workType !== role) return null;
    activeShift = data.shift;
    $("active-shift-card").hidden = false;
    $("start-shift").hidden = Boolean(activeShift);
    $("pause-shift").hidden = !activeShift || activeShift.status !== "active";
    $("resume-shift").hidden = !activeShift || activeShift.status !== "paused";
    $("complete-shift").hidden = !activeShift;
    $("active-shift-timer").hidden = !activeShift;
    if (activeShift) {
      const started = new Date(`${activeShift.started_at.replace(" ", "T")}+03:00`);
      $("active-shift-title").textContent =
        activeShift.status === "paused" ? "Смена на паузе" : "Смена идёт";
      $("active-shift-status").textContent =
        activeShift.status === "paused" ? "На паузе" : "В работе";
      $("active-shift-status").classList.toggle(
        "is-paused",
        activeShift.status === "paused",
      );
      $("active-shift-status").classList.toggle(
        "is-active",
        activeShift.status === "active",
      );
      $("active-shift-clock-state").textContent =
        activeShift.status === "paused" ? "Пауза" : "Идёт";
      $("active-shift-caption").textContent =
        `Начало: ${started.toLocaleString("ru-RU", {timeZone: "Europe/Moscow"})}${activeShift.district ? ` · район ${activeShift.district}` : ""}`;
      syncActiveShiftTimer();
      syncShiftHoursInput();
    } else {
      $("active-shift-title").textContent = "Смена не начата";
      $("active-shift-status").textContent = "Ожидание";
      $("active-shift-status").classList.remove("is-active", "is-paused");
      $("active-shift-card").classList.remove("is-paused");
      $("active-shift-timer").classList.remove("is-paused");
      $("active-shift-caption").textContent = "";
      syncActiveShiftTimer();
      $("active-shift-elapsed").textContent = "00:00:00";
      $("active-shift-paused-duration").textContent = "00:00:00";
      syncShiftHoursInput();
    }
    renderMyShift();
    return activeShift;
  }

  $("start-shift").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    if (button.disabled) return;
    button.disabled = true;
    $("active-shift-message").textContent = "";
    try {
      await api("/api/shifts/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          work_type: workType,
          district: $("shift-district").value || null,
        }),
      });
      await loadActiveShift();
      $("active-shift-message").textContent = "Смена начата.";
    } catch (error) {
      $("active-shift-message").textContent = error.message || "Не удалось начать смену.";
    } finally { button.disabled = false; }
  });

  async function changeActiveShift(action) {
    if (!activeShift) return;
    try {
      await api(`/api/shifts/${activeShift.id}/active`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action }),
      });
      await loadActiveShift();
    } catch (error) {
      $("active-shift-message").textContent =
        error.message || "Не удалось изменить статус смены.";
    }
  }

  $("pause-shift").addEventListener("click", () => changeActiveShift("pause"));
  $("resume-shift").addEventListener("click", () => changeActiveShift("resume"));
  async function ensureManualDistricts() {
    const select = $("shift-district");
    if (select.options.length > 1) return;
    const response = await fetch("/static/district-centers.json");
    if (!response.ok) return;
    const list = Object.keys((await response.json()).districts || {});
    if (select.options.length === 1) {
      list.sort((a, b) => a.localeCompare(b, "ru")).forEach((district) => select.add(new Option(district, district)));
    }
  }

  function openManualShift() {
    if (!setView("shifts")) return;
    const form = $("shift-form");
    if (completingActiveShiftId !== null || editingShiftId !== null) {
      if (!confirmLeave()) return;
      form.reset();
      setWorkDate();
      resetShiftEditMode();
    }
    ensureManualDistricts().catch(() => {});
    updateShiftPreview();
  }

  function openActiveShiftForCompletion() {
    if (!activeShift || !setView("shifts") || !confirmLeave()) return;
    const form = $("shift-form");
    form.reset();
    resetShiftEditMode();
    completingActiveShiftId = activeShift.id;
    const district = activeShift.district;
    if (district) {
      ensureManualDistricts().then(() => {
        if (completingActiveShiftId !== null && !form.elements.district.value) form.elements.district.value = district;
      }).catch(() => {});
    }
    setWorkDate(activeShift.started_at.slice(0, 10));
    syncShiftHoursInput();
    updateShiftPreview();
  }
  $("complete-shift").addEventListener("click", openActiveShiftForCompletion);


  document.querySelectorAll("[data-news-kind]").forEach((button) => {
    button.addEventListener("click", () => {
      newsKind = button.dataset.newsKind;
      newsCategory = "";
      document.querySelectorAll("[data-news-kind]").forEach((item) => {
        item.classList.toggle("active", item === button);
      });
      loadNews().catch(showError);
    });
  });

  $("news-submit-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    $("news-submit-message").textContent = "";
    try {
      await api("/api/news/submissions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: form.elements.title.value.trim(),
          summary: form.elements.summary.value.trim(),
          category_slug: form.elements.category_slug.value,
          source_url: form.elements.source_url.value.trim(),
          image_url: form.elements.image_url.value.trim(),
        }),
      });
      form.reset();
      $("news-submit-message").textContent =
        "Предложение отправлено на модерацию.";
    } catch (error) {
      $("news-submit-message").textContent =
        error.message || "Не удалось отправить новость.";
    }
  });

  $("goal-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const target = Number(form.elements.target_value.value);
    $("goal-message").textContent = "";
    try {
      await api("/api/goals", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          work_type: workType,
          period_type: form.elements.period_type.value,
          metric_type: form.elements.metric_type.value,
          target_value: target,
        }),
      });
      form.reset();
      dirtyForms.delete(form);
      $("goal-message").textContent = "Цель сохранена.";
      await loadDiaryGoals();
    } catch (error) {
      $("goal-message").textContent = error.message || "Не удалось сохранить цель.";
    }
  });

  async function refreshAfterPayment() {
    for (let attempt = 0; attempt < 15; attempt += 1) {
      await new Promise((resolve) => window.setTimeout(resolve, 1000));
      const profile = await loadProfile(workType);
      if (
        profile.subscription
        && profile.subscription.status === "paid"
        && Number(profile.subscription.paid_until) > paymentBaselinePaidUntil
      ) {
        paymentInProgress = false;
        paymentBaselinePaidUntil = 0;
        closeSubscriptionDialog();
        await loadDashboard();
        return;
      }
    }
    paymentInProgress = false;
    paymentBaselinePaidUntil = 0;
    updateSubscriptionSelection(currentSubscription || {});
    $("subscription-message").textContent =
      "Если платёж прошёл, дождись подтверждения ЮKassa и обнови профиль.";
  }

  function cancelSubscriptionPromoCheck() {
    window.clearTimeout(subscriptionPromoTimer);
    subscriptionPromoRequest?.abort();
    subscriptionPromoRequest = null;
    subscriptionPromoQuote = null;
  }

  function scheduleSubscriptionPromoCheck(delay = 220) {
    cancelSubscriptionPromoCheck();
    const input = $("subscription-promo-code");
    const status = $("subscription-promo-preview");
    const code = input.value.trim();
    const plan = selectedPlanId;
    if (code) $("subscription-consent").checked = false;
    updateSubscriptionSelection(currentSubscription || {});
    status.textContent = code ? "Проверяем промокод…" : "";
    if (!code) return;
    subscriptionPromoTimer = window.setTimeout(async () => {
      const controller = new AbortController();
      subscriptionPromoRequest = controller;
      const timeout = window.setTimeout(() => controller.abort(), 12000);
      const isCurrent = () => subscriptionPromoRequest === controller
        && input.value.trim() === code && selectedPlanId === plan;
      try {
        const preview = await (await api("/api/subscription/promo-preview", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ promo_code: code, plan_id: plan }),
          signal: controller.signal,
        })).json();
        if (!isCurrent()) return;
        if (preview.valid && preview.plan_id === plan
            && Number.isSafeInteger(preview.amount_kopeks) && preview.amount_kopeks > 0) {
          subscriptionPromoQuote = { ...preview, input: code };
          status.textContent = `Промокод подтверждён. Скидка ${preview.discount_percent}%.`;
          updateSubscriptionSelection(currentSubscription || {});
        } else {
          const messages = {
            "A partner cannot use their own promo code": "Партнёр не может применить свой промокод.",
            "Zero amount is not supported": "Этот промокод обнуляет цену. Оплата на 0 ₽ недоступна.",
          };
          status.textContent = messages[preview.reason] || "Промокод не найден или отключён.";
        }
      } catch (error) {
        if (isCurrent()) {
          status.textContent = error.status === 401
            ? "Открой Mini App заново из Telegram, чтобы проверить промокод."
            : "Не удалось проверить промокод. Проверь подключение и повтори проверку.";
        }
      } finally {
        window.clearTimeout(timeout);
        if (subscriptionPromoRequest === controller) subscriptionPromoRequest = null;
      }
    }, delay);
  }

  $("subscription-promo-code").addEventListener("input", () => {
    $("subscription-consent").checked = false;
    scheduleSubscriptionPromoCheck();
  });
  $("subscription-promo-check").addEventListener("click", () => scheduleSubscriptionPromoCheck(0));

  $("subscription-consent").addEventListener("change", (event) => {
    updateSubscriptionSelection(currentSubscription || {});
  });
  document.querySelector(".subscription-consent a").addEventListener("click", () => {
    $("subscription-terms").open = true;
  });
  async function startSubscriptionPayment(button) {
    const code = $("subscription-promo-code").value.trim();
    const quote = currentPromoQuote();
    const offer = premiumOffer(currentSubscription || {});
    if (!offer || button.disabled || (code && !quote)) return;
    subscriptionPaymentSubmitting = true;
    updateSubscriptionSelection(currentSubscription || {});
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 35000);
    paymentBaselinePaidUntil =
      Number(currentSubscription && currentSubscription.paid_until) || 0;
    $("subscription-message").textContent = "Переходим к защищённой оплате ЮKassa…";
    try {
      const result = await (await api("/api/subscription/payment", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          accept_terms: $("subscription-consent").checked,
          plan_id: selectedPlanId,
          promo_code: quote?.code || "",
          expected_amount_kopeks: quote?.amount_kopeks ?? offer.price_rub * 100,
        }),
        signal: controller.signal,
      })).json();
      paymentInProgress = true;
      $("subscription-message").textContent =
        "После оплаты вернись сюда — статус обновится автоматически.";
      if (tg && tg.openLink) {
        tg.openLink(result.confirmation_url);
      } else {
        window.location.assign(result.confirmation_url);
      }
    } catch (error) {
      paymentBaselinePaidUntil = 0;
      if (error.status !== 409) showError(error);
      $("subscription-message").textContent = error.message || "Не удалось создать счёт.";
      if (code && [400, 409].includes(error.status)) scheduleSubscriptionPromoCheck();
    } finally {
      window.clearTimeout(timeout);
      subscriptionPaymentSubmitting = false;
      updateSubscriptionSelection(currentSubscription || {});
    }
  }

  $("subscription-cancel-button").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    $("subscription-message").textContent = "";
    try {
      await api("/api/subscription/cancel-renewal", { method: "POST" });
      await loadProfile(workType);
      showSubscriptionScreen(currentSubscription);
      $("subscription-message").textContent =
        "Автопродление отключено. Доступ останется до конца оплаченного периода.";
    } catch (error) {
      showError(error);
      $("subscription-message").textContent =
        error.message || "Не удалось отключить автопродление.";
    } finally {
      button.disabled = false;
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && paymentInProgress) {
      refreshAfterPayment().catch(showError);
    }
  });
  window.addEventListener("focus", () => {
    if (paymentInProgress) refreshAfterPayment().catch(showError);
  });

  $("subscribe-button").addEventListener("click", (event) => {
    startSubscriptionPayment(event.currentTarget);
  });
  $("profile-subscription-button").addEventListener("click", () => {
    showSubscriptionScreen(currentSubscription);
  });
  $("partner-payout-request").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    if (!window.confirm(
      "Запросить выплату всего доступного партнёрского баланса? Сумма будет зарезервирована до решения администратора.",
    )) return;
    button.disabled = true;
    try {
      await api("/api/partner/payout", { method: "POST" });
      await loadPartnerProfile();
      showToast("Запрос на выплату отправлен администратору.");
    } catch (error) {
      showError(error);
      button.disabled = false;
    }
  });

  let orderEditor = { mode: "manual", explicitDate: false };
  const orderForm = $("order-editor");

  function orderDemandDescription(demand) {
    const statuses = {
      unknown_source: "Уточни сервис, если это заказ Яндекс Про.",
      unknown_bonus: "На скриншотах не найден процент надбавки.",
      unknown_base: "Укажи уровень в неделю заказа или известную базовую надбавку.",
      unknown_format: "Уточни, что означает распознанный процент.",
      unknown_program: "Укажи подходящую программу или известную базовую надбавку.",
      unknown_date: "Укажи дату заказа по Москве.",
      below_base: "Распознанная надбавка ниже базы. Наблюдение исключено.",
      conflicting_ocr: "Распознанные проценты расходятся. Наблюдение исключено.",
      valid: `Надбавка за спрос · ${demand.demand_pp} п. п.`,
    };
    const parts = [
      demand.ocr_total_percent == null ? "" : `Распознано всего ${demand.ocr_total_percent}%.`,
      demand.ocr_ambiguous_percent == null ? "" : `Надбавка без разбивки · ${demand.ocr_ambiguous_percent}%.`,
      demand.ocr_demand_percent == null ? "" : `Распознанная надбавка за спрос ${demand.ocr_demand_percent}%.`,
      demand.base_percent == null ? "" : `Используемая база ${demand.base_percent}%.`,
      statuses[demand.status],
    ];
    return parts.filter(Boolean).join(" ");
  }

  function updateOrderDate() {
    const day = $("order-day");
    const hint = $("order-date-message");
    const time = $("order-completed").value || $("order-started").value;
    const date = time.slice(0, 10);
    if (orderEditor.mode === "manual" && !orderEditor.explicitDate) {
      day.value = date || getMoscowDateValue();
    }
    const mismatch = date && day.value && date !== day.value;
    const message = mismatch ? "Дата заказа не совпадает с указанным временем по Москве." : "";
    day.setCustomValidity(message);
    day.setAttribute("aria-invalid", String(Boolean(mismatch)));
    hint.textContent = message;
    hint.hidden = !mismatch;
  }

  $("order-day").addEventListener("input", () => {
    orderEditor.explicitDate = Boolean($("order-day").value);
    updateOrderDate();
  });
  for (const id of ["order-started", "order-completed"]) {
    $(id).addEventListener("input", updateOrderDate);
  }

  function prepareOrderEditor(mode, record = {}, focusPickup = false) {
    orderEditor = { mode, record, explicitDate: Boolean(record.entered_work_date), reviewedMatches: [], savedValues: null };
    orderForm.reset();
    $("order-editor-title").textContent = {
      manual: "Записать заказ вручную", candidate: "Проверить распознанный заказ",
      edit: "Исправить заказ",
    }[mode];
    $("order-finished-label").hidden = mode === "edit";
    $("order-finished").required = mode !== "edit";
    $("order-editor-reset").hidden = mode === "manual";
    $("order-editor-message").textContent = mode === "candidate" && !record.entered_work_date
      && !record.started_at && !record.completed_at
      ? "Если дата неизвестна, заказ попадёт в день загрузки." : "";
    $("order-gross").value = record.gross_payment_amount_kopeks == null
      ? "" : record.gross_payment_amount_kopeks / 100;
    $("order-cost").value = record.cash_cost_kopeks == null ? "" : record.cash_cost_kopeks / 100;
    $("order-distance").value = record.distance_km ?? "";
    $("order-day").value = record.entered_work_date ?? (mode === "manual" ? getMoscowDateValue() : "");
    $("order-day").required = mode === "manual";
    for (const [id, key] of [["order-started", "started_at"], ["order-completed", "completed_at"]]) {
      $(id).value = (record[key] || "").replace(" ", "T");
    }
    const demand = record.courier_demand;
    $("order-demand-settings").hidden = demand?.rules_version !== 2;
    if (demand?.rules_version === 2) {
      $("order-demand-message").textContent = orderDemandDescription(demand);
      $("order-demand-source").value = demand.source === "yandex_pro" ? demand.source : "";
      $("order-demand-base").value = demand.base_override ?? "";
      $("order-demand-format").value = demand.format || "";
      $("order-demand-program").value = demand.program || "";
      $("order-demand-level").value = demand.order_level || "";
      $("order-demand-format-field").hidden = demand.ocr_ambiguous_percent == null
        || demand.ocr_total_percent != null || demand.ocr_demand_percent != null;
      updateOrderDemandFields();
    }
    const showPickup = demand?.rules_version === 2
      || (mode === "edit" && record.work_type === "courier" && record.source === "telegram_screenshot");
    $("order-pickup-field").hidden = !showPickup;
    const district = $("order-demand-district");
    district.disabled = true;
    if (showPickup) {
      plannerDistricts().then((names) => {
        if (orderEditor.record !== record) return;
        district.replaceChildren(new Option("Район не указан", ""));
        names.forEach((name) => district.add(new Option(name, name)));
        district.value = record.pickup_district || demand?.district || "";
        if (mode === "candidate" && !demand?.district && names.includes(record.pickup_suggestion)) {
          const option = Array.from(district.options).find((item) => item.value === record.pickup_suggestion);
          option.textContent = `Подтвердить: ${record.pickup_suggestion}`;
          $("order-demand-message").textContent += ` Предложение по скриншоту: ${record.pickup_suggestion}. Выбери район забора.`;
        }
        district.disabled = false;
        if (focusPickup && shell.dataset.activeView === "order" && !orderForm.contains(document.activeElement)) {
          district.focus();
        }
      }).catch(() => {
        if (orderEditor.record === record) {
          $("order-editor-message").textContent = "Справочник районов недоступен. Сохранённый район не изменится.";
        }
      });
    }
    $("order-day").max = getMoscowDateValue();
    updateOrderDate();
    $("order-matches").hidden = true;
    $("order-save").textContent = mode === "candidate" ? "Подтвердить заказ" : "Сохранить заказ";
  }

  function updateOrderDemandFields() {
    const demand = orderEditor.record?.courier_demand;
    const combined = demand?.ocr_demand_percent == null
      && (demand?.ocr_total_percent != null || $("order-demand-format").value === "combined");
    $("order-demand-program-fields").hidden = !combined;
    $("order-demand-level-field").hidden = $("order-demand-program").value !== "moscow_rating";
    $("order-demand-base").closest(".field").hidden = !combined;
  }
  $("order-demand-format").addEventListener("change", updateOrderDemandFields);
  $("order-demand-program").addEventListener("change", updateOrderDemandFields);

  function readOrderEditor() {
    const optional = (id) => $(id).value === "" ? null : $(id).valueAsNumber;
    const details = {
      gross_payment_amount_kopeks: Math.round($("order-gross").valueAsNumber * 100),
      cash_cost_kopeks: $("order-cost").value === "" ? null : Math.round($("order-cost").valueAsNumber * 100),
      distance_km: optional("order-distance"),
      entered_work_date: $("order-day").value || null,
      started_at: $("order-started").value || null,
      completed_at: $("order-completed").value || null,
    };
    if (orderEditor.record?.courier_demand?.rules_version === 2) {
      details.demand_context = {
        source: $("order-demand-source").value || null,
        base_override: optional("order-demand-base"),
        format: $("order-demand-format").value || null,
        program: $("order-demand-program").value || null,
        order_level: $("order-demand-level").value || null,
      };
    }
    if (!$("order-demand-district").disabled) {
      details.demand_context ||= {};
      details.demand_context.district = $("order-demand-district").value || null;
    }
    return details;
  }

  function renderPossibleMatches(editor, matches) {
    const box = $("order-matches");
    box.replaceChildren();
    box.hidden = false;
    const introduction = document.createElement("p");
    introduction.textContent = "Есть похожие заказы. Если нужный заказ уже записан, оставь его в истории.";
    box.append(introduction);
    matches.forEach((match) => {
      const row = document.createElement("p");
      row.textContent = `№${match.id} · ${match.completed_at || match.started_at || match.work_date} · ${orderCurrency.format(match.gross_payment_amount_kopeks / 100)}`
        + (match.distance_km == null ? "" : ` · ${match.distance_km} км`);
      box.append(row);
    });
    const distinct = document.createElement("button");
    distinct.type = "button";
    distinct.className = "text-button";
    distinct.textContent = "Это другой заказ";
    distinct.addEventListener("click", () => {
      editor.reviewedMatches = matches.map(({ id }) => id);
      orderForm.requestSubmit();
    });
    const history = document.createElement("button");
    history.type = "button";
    history.className = "text-button";
    history.textContent = editor.mode === "edit" ? "Оставить без изменений" : "Это тот же заказ";
    history.addEventListener("click", async () => {
      if (editor.busy) return;
      history.disabled = true;
      try {
        if (editor.mode === "candidate") {
          await api(`/api/order-candidates/${editor.record.id}`, {
            method: "DELETE", body: JSON.stringify({ confirm: true, revision: editor.record.revision }),
          });
        }
        prepareOrderEditor("manual");
        if (editor.mode === "edit") await showOrderDetail(editor.record);
        else setView("orderlist");
      } catch (error) { showError(error); }
      finally { history.disabled = false; }
    });
    box.append(distinct, history);
  }

  prepareOrderEditor("manual");
  $("order-editor-reset").addEventListener("click", () => prepareOrderEditor("manual"));
  orderForm.addEventListener("input", () => {
    orderEditor.reviewedMatches = [];
    $("order-matches").hidden = true;
  });
  orderForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const editor = orderEditor;
    if (editor.busy) return;
    editor.busy = true;
    $("order-save").disabled = true;
    $("order-editor-reset").disabled = true;
    const message = $("order-editor-message");
    try {
      const details = readOrderEditor();
      const values = JSON.stringify(details);
      let response;
      if (editor.mode === "candidate") {
        const path = `/api/order-candidates/${editor.record.id}`;
        if (editor.savedValues !== values) {
          const updated = await api(path, { method: "PATCH", returnConflict: true,
            body: JSON.stringify({ ...details, revision: editor.record.revision }) });
          if (updated.status === 409) {
            message.textContent = "Черновик изменился. Открой его заново из сообщения бота.";
            return;
          }
          editor.record.revision = (await updated.json()).revision;
          editor.savedValues = values;
        }
        response = await api(path, { method: "POST", returnConflict: true,
          body: JSON.stringify({ completed: true, revision: editor.record.revision,
            reviewed_matches: editor.reviewedMatches }) });
      } else if (editor.mode === "edit") {
        response = await api(`/api/orders/${editor.record.id}`, { method: "PATCH", returnConflict: true,
          body: JSON.stringify({ ...details, revision: editor.record.revision,
            reviewed_matches: editor.reviewedMatches }) });
      } else {
        if (!editor.requestKey) editor.requestKey = window.crypto.randomUUID();
        response = await api("/api/orders/manual", { method: "POST", returnConflict: true,
          body: JSON.stringify({ ...details, work_type: workType, completed: true,
            request_key: editor.requestKey, reviewed_matches: editor.reviewedMatches }) });
      }
      const result = await response.json();
      if (response.status === 409) {
        if (result.reason === "possible_duplicate") {
          message.textContent = "Запись ждёт решения.";
          renderPossibleMatches(editor, result.matches);
        } else {
          message.textContent = result.reason === "original_cancelled"
            ? "Этот заказ уже отменён. Открой историю." : "Запись изменилась. Открой её заново.";
        }
        return;
      }
      dirtyForms.delete(orderForm);
      if (editor.fromEstimate) clearEstimate();
      prepareOrderEditor("manual");
      await showOrderDetail(result.order);
      loadDashboard().catch(showError);
    } catch (error) {
      message.textContent = error.status === 404 ? "Черновик больше недоступен." : error.message;
    } finally {
      editor.busy = false;
      $("order-save").disabled = false;
      $("order-editor-reset").disabled = false;
    }
  });

  async function openOrderCandidate(id) {
    setView("order");
    const candidate = await (await api(`/api/order-candidates/${id}`)).json();
    prepareOrderEditor("candidate", candidate);
    $("order-editor-title").scrollIntoView({ block: "start" });
  }

  function manualOrderMinutes(start, completed) {
    // API timestamps are Moscow wall-clock values. Use a common offset for
    // subtraction so the device's timezone never affects elapsed time.
    const parse = (stamp) => {
      if (typeof stamp !== "string" || !/^\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::\d\d)?$/.test(stamp)) return NaN;
      const iso = stamp.replace(" ", "T");
      const seconds = iso.length === 16 ? iso + ":00" : iso;
      const time = Date.parse(seconds + "Z");
      return Number.isFinite(time) && new Date(time).toISOString().slice(0, 19) === seconds ? time : NaN;
    };
    return (parse(completed) - parse(start)) / 60000;
  }

  function renderOrderFinance(order, cancelled) {
    const costs = order.cash_cost_kopeks;
    const hasCosts = Number.isSafeInteger(costs) && costs >= 0;
    const gross = order.gross_payment_amount_kopeks;
    const hasGross = Number.isSafeInteger(gross) && gross >= 0;
    const net = hasCosts && hasGross ? (gross - costs) / 100 : null;
    $("order-detail-finance").hidden = cancelled || !hasCosts;
    $("order-detail-net").classList.toggle("negative", net < 0);
    renderIncomeSplit($("order-split"), gross, costs, !cancelled && net != null);
    $("order-detail-expenses").textContent = hasCosts ? orderCurrency.format(costs / 100) : "—";
    $("order-detail-net").textContent = net == null ? "—" : orderCurrency.format(net);

    const rates = calculateIncomeRates(!cancelled ? net : null,
      manualOrderMinutes(order.started_at, order.completed_at), order.distance_km);
    $("order-detail-hour-metric").hidden = rates.rate == null;
    $("order-detail-km-metric").hidden = rates.perKm == null;
    $("order-detail-rates").hidden = rates.rate == null && rates.perKm == null;
    $("order-detail-hour").textContent = rates.rate == null ? "" : orderCurrency.format(rates.rate) + "/ч";
    $("order-detail-km").textContent = rates.perKm == null ? "" : orderCurrency.format(rates.perKm) + "/км";
    const notes = [];
    if (!cancelled && !hasCosts) notes.push("Укажи расходы по заказу, чтобы увидеть чистый доход и ставки.");
    if (!cancelled && net != null) {
      if (rates.rate != null) notes.push("Ставка за время заказа, без простоев между заказами.");
      if (rates.rate == null) notes.push("Для ставки за час укажи начало и завершение заказа.");
      if (rates.perKm == null) notes.push("Для ставки за километр укажи расстояние больше нуля.");
    }
    const financeNote = $("order-detail-finance-note");
    financeNote.hidden = !notes.length;
    financeNote.textContent = notes.join(" ");
    return hasCosts;
  }

  async function showOrderDetail(order) {
    const container = $("order-accounting");
    container.replaceChildren();
    const cancelled = order.verification_status === "cancelled";
    $("order-invite").hidden = cancelled || order.cash_cost_kopeks == null;
    $("order-detail-title").textContent = order.source === "manual" ? "Ручная запись заказа" : "Заказ из скриншота";
    $("order-detail-gross").textContent = orderCurrency.format(order.gross_payment_amount_kopeks / 100);
    $("order-detail-status").textContent = cancelled ? "Отменён" : "Подтверждён";
    $("order-detail-meta").textContent = order.work_date.split("-").reverse().join(".")
      + (order.work_date_source === "upload" ? " · дата загрузки" : "");
    $("order-detail-route").textContent = [
      order.pickup_district || order.courier_demand?.district,
      order.courier_demand ? orderDemandDescription(order.courier_demand) : "",
    ].filter(Boolean).join(" · ");
    const hasCosts = renderOrderFinance(order, cancelled);
    setView("orderresult");
    const status = document.createElement("p");
    status.textContent = cancelled ? "Отменённый заказ исключён из итогов."
      : order.accounting_status === "needs_reconciliation"
        ? "Сумма пока исключена из общей выручки. Укажи, входит ли выплата в смену."
        : order.accounting_status === "included" ? "Выплата входит в выручку выбранной смены."
          : "Выплата учтена отдельно.";
    container.append(status);
    const path = `/api/orders/${order.id}`;
    if (!cancelled) {
      const editField = (label, field, primary) => {
        const edit = document.createElement("button");
        edit.type = "button";
        edit.className = primary ? "primary-button" : "text-button";
        edit.textContent = label;
        edit.addEventListener("click", () => {
          if (!setView("order")) return;
          prepareOrderEditor("edit", order, field === "order-demand-district");
          if (field === "order-demand-district") $("order-pickup-field").scrollIntoView({ block: "center" });
          else if (field) $(field).focus();
          else $("order-editor-title").scrollIntoView({ block: "start" });
        });
        container.append(edit);
      };
      if (!hasCosts) editField("Указать расходы", "order-cost", true);
      if (isMissingPickup(order)) editField("Указать район забора", "order-demand-district", hasCosts);
      else if (hasCosts) editField("Исправить заказ", null, false);
    }
    const { history } = await (await api(path)).json();
    if (!container.contains(status)) return;
    if (!cancelled) {
      const cancel = document.createElement("button");
      cancel.type = "button";
      cancel.className = "text-button danger-button";
      cancel.textContent = "Отменить заказ";
      cancel.addEventListener("click", async () => {
        const prompt = order.accounting_status === "included"
          ? "Отменить запись заказа? Проверь выручку связанной смены отдельно."
          : "Отменить заказ и исключить его из итогов?";
        if (!window.confirm(prompt)) return;
        cancel.disabled = true;
        try {
          const response = await api(path, { method: "DELETE", returnConflict: true,
            body: JSON.stringify({ confirm: true, revision: order.revision }) });
          const result = await response.json();
          if (response.status === 409) {
            showToast("Запись изменилась. Открой её заново.");
            return;
          }
          await showOrderDetail(result.order);
          await loadDashboard();
        } catch (error) { showError(error); }
        finally { cancel.disabled = false; }
      });
      const options = document.createElement("details");
      const heading = document.createElement("summary");
      heading.textContent = "Учёт и отмена заказа";
      options.append(heading, cancel);
      container.append(options);
      const { shifts } = await (await api(path + "/reconcile")).json();
      if (!container.contains(status)) return;
      const select = document.createElement("select");
      select.setAttribute("aria-label", "Смена, в которую входит выплата");
      select.add(new Option("Выбрать смену", ""));
      shifts.forEach((shift) => select.add(new Option(
        `${shift.work_date} · ${currency.format(shift.gross_income)} · №${shift.id}`, String(shift.id))));
      select.value = order.linked_shift_id == null ? "" : String(order.linked_shift_id);
      const accountingButton = (label, mode) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "text-button";
        button.textContent = label;
        button.addEventListener("click", async () => {
          if (mode === "included" && !select.value) {
            select.focus();
            showToast("Выбери смену, в которую входит заказ.");
            return;
          }
          button.disabled = true;
          try {
            await api(path + "/reconcile", { method: "POST", body: JSON.stringify({
              mode, shift_id: mode === "included" ? Number(select.value) : null, revision: order.revision,
            }) });
            const latest = await (await api(path)).json();
            await showOrderDetail(latest.order);
            await loadDashboard();
          } catch (error) { showError(error); }
          finally { button.disabled = false; }
        });
        return button;
      };
      const pending = order.accounting_status === "needs_reconciliation";
      const actions = document.createElement("div");
      if (shifts.length) actions.append(select, accountingButton("Входит в выручку смены", "included"));
      // Counted auto orders may still be pinned as separate income before a shift is entered.
      if (order.accounting_mode !== "additional") {
        actions.append(accountingButton(pending || order.accounting_status === "included"
          ? "Учитывать отдельно" : "Всегда отдельно от смены", "additional"));
      }
      if (pending) container.insertBefore(actions, options);
      else options.insertBefore(actions, cancel);
    }
    if (history.length) {
      const log = document.createElement("details");
      const heading = document.createElement("summary");
      heading.textContent = "История изменений";
      log.append(heading);
      const labels = { edited: "Исправлен", cancelled: "Отменён", reconciled: "Учёт изменён" };
      const info = (data) => {
        const gross = orderCurrency.format(data.gross_payment_amount_kopeks / 100);
        const cost = data.cash_cost_kopeks == null ? "расходы неизвестны"
          : `расходы ${orderCurrency.format(data.cash_cost_kopeks / 100)}`;
        const accounting = data.linked_shift_id ? `смена №${data.linked_shift_id}`
          : data.accounting_mode === "additional" ? "отдельный доход" : "учёт по дате";
        return [data.work_date, gross, cost, data.distance_km == null ? null : `${data.distance_km} км`,
          data.started_at, data.completed_at, accounting,
          data.pickup_district || data.courier_demand?.district,
          data.courier_demand ? orderDemandDescription(data.courier_demand) : null].filter(Boolean).join(" · ");
      };
      history.forEach((change) => {
        const row = document.createElement("p");
        const date = new Date(change.changed_at);
        row.textContent = `${labels[change.action]} · ${date.toLocaleString("ru-RU", { timeZone: "Europe/Moscow" })} · ${info(change.before_data)} → ${info(change.after_data)}`;
        log.append(row);
      });
      container.append(log);
    }
  }

  function renderOcrConsent(ocr) {
    const status = $("privacy-ocr-status");
    const actions = $("privacy-ocr-actions");
    actions.replaceChildren();
    status.textContent = !ocr.version
      ? "Документ пока недоступен. OCR выключен, ручной ввод доступен."
      : (ocr.accepted ? "Согласие действует" : ocr.revoked ? "Согласие отозвано" : "Согласие не принято")
        + " · версия " + ocr.version + (ocr.effective_date ? " · с " + ocr.effective_date : "");
    const button = (label, action) => {
      const control = document.createElement("button");
      control.type = "button";
      control.className = "text-button";
      control.textContent = label;
      control.addEventListener("click", async () => {
        control.disabled = true;
        try { await action(); }
        catch (error) { status.textContent = error.message; }
        finally { control.disabled = false; }
      });
      actions.append(control);
    };
    const update = async (action, version) => {
      const response = await api("/api/privacy/consents", {method: "POST", returnConflict: true,
        body: JSON.stringify({document: "ocr", action, version})});
      await renderPrivacyConsents();
      if (response.status === 409) status.textContent += " Состояние изменилось. Проверь текущую версию.";
    };
    if (ocr.version) {
      const documentLink = document.createElement("a");
      documentLink.href = "/legal/ocr";
      documentLink.rel = "noopener";
      documentLink.target = "_blank";
      documentLink.textContent = "Прочитать согласие OCR";
      actions.append(documentLink);
      if (!ocr.accepted) button("Принять согласие OCR", () => update("accepted", ocr.version));
      else {
        status.textContent += ". Отправь два скриншота одним альбомом в чат с ботом.";
        button("Вернуться в чат с ботом", () => {
          if (typeof tg?.close === "function") tg.close();
          else showToast("Вернись в чат с MOVENTA и отправь альбом.");
        });
      }
    }
    if (ocr.revocable_version) button("Отозвать согласие OCR", () => update("revoked", ocr.revocable_version));
  }

  async function renderPrivacyConsents() {
    const container = $("privacy-consents");
    let consents;
    try {
      consents = await (await api("/api/privacy/consents")).json();
    } catch (error) {
      $("privacy-ocr-actions").replaceChildren();
      $("privacy-ocr-status").textContent = "Не удалось проверить согласие. Ручной ввод доступен.";
      throw error;
    }
    renderOcrConsent(consents.ocr);
    container.replaceChildren();
    const labels = { terms: "Пользовательское соглашение", privacy: "Политика обработки данных", geolocation: "Геолокация",
      marketing: "Рекламные сообщения" };
    Object.entries(labels).forEach(([name, label]) => {
      const line = document.createElement("p");
      const link = document.createElement("a");
      link.href = `/legal/${name}`;
      link.target = "_blank";
      link.rel = "noopener";
      link.textContent = label;
      line.append(link, " ");
      const consent = consents[name];
      if (!consent.version) line.append("· документ пока недоступен ");
      else if (consent.accepted) line.append(name === "privacy" ? "· ознакомление зафиксировано " : "· принято ");
      else if (consent.revoked) line.append("· отозвано ");
      else line.append("· не принято в текущей редакции ");
      const addAction = (label, version, action) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "text-button";
        button.textContent = label;
        button.addEventListener("click", async () => {
          button.disabled = true;
          try {
            await api("/api/privacy/consents", { method: "POST", body: JSON.stringify({
              document: name, version, action,
            }) });
            await renderPrivacyConsents();
          } catch (error) { showError(error); }
          finally { button.disabled = false; }
        });
        line.append(button);
      };
      if (consent.version && !consent.accepted) {
        addAction(name === "privacy" ? "Ознакомился" : "Принять", consent.version,
          name === "privacy" ? "acknowledged" : "accepted");
      }
      if (consent.revocable_version) addAction("Отозвать", consent.revocable_version, "revoked");
      container.append(line);
    });
  }

  async function renderSupportRequests() {
    const path = "/api/support/requests";
    const data = await (await api(path)).json();
    const contact = $("general-support-contact");
    contact.hidden = !data.contact;
    if (data.contact) contact.href = data.contact;
    const statuses = { received: "Получено", in_review: "На рассмотрении", closed: "Закрыто" };
    const topics = { app: "Ошибка приложения", forecast: "Прогноз", data: "Мои данные",
      deletion: "Запрос на удаление", other: "Другое" };
    function render(container, cases, staff) {
      container.replaceChildren();
      for (const item of cases) {
        const row = document.createElement("p");
        row.textContent = `№${item.id} · ${topics[item.category]} · ${statuses[item.status]} `;
        if (staff && item.status !== "closed") {
          const button = document.createElement("button");
          button.className = "text-button";
          button.textContent = item.status === "received" ? "Взять в работу" : "Закрыть";
          button.addEventListener("click", async () => {
            button.disabled = true;
            try {
              await api(`/api/admin/support/requests/${item.id}`, {
                method: "PATCH", body: JSON.stringify({ status: item.status === "received" ? "in_review" : "closed" }),
              });
              await renderSupportRequests();
            } catch (error) { showError(error); }
            finally { button.disabled = false; }
          });
          row.append(button);
        }
        container.append(row);
      }
    }
    render($("my-support-requests"), data.requests, false);
    const staff = $("staff-support-requests");
    staff.hidden = !data.staff;
    if (data.staff) {
      render(staff, (await (await api("/api/admin/support/requests")).json()).requests, true);
    }
  }

  $("support-request-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = event.currentTarget.querySelector("button");
    button.disabled = true;
    try {
      const response = await api("/api/support/requests", { method: "POST",
        body: JSON.stringify({ category: $("support-category").value }) });
      $("support-request-message").textContent = `Обращение №${(await response.json()).id} зарегистрировано.`;
      await renderSupportRequests();
    } catch (error) { showError(error); }
    finally { button.disabled = false; }
  });

  function nullableMoney(value, suffix = "") {
    return value == null ? "—" : orderCurrency.format(value) + suffix;
  }

  function renderFinancialSummary({ summary, period: selectedPeriod }) {
    const gross = summary.gross_income + summary.tips;
    const coverage = summary.expense_coverage;
    const shifts = coverage?.shifts || { known: 0, total: summary.shifts };
    const orders = coverage?.orders || { known: 0, total: 0 };
    const hasRecords = shifts.total + orders.total > 0 || gross > 0;
    const pending = summary.orders_needing_reconciliation;
    const knowsCosts = hasRecords && summary.net_income != null;
    const money = (value) => value == null ? "—" : orderCurrency.format(value);
    $("finance-net").textContent = knowsCosts ? money(summary.net_income) : "—";
    $("finance-gross").textContent = hasRecords ? money(gross) : "—";
    const recordedCosts = summary.recorded_expenses || (shifts.known + orders.known > 0 ? 0 : null);
    $("finance-expenses").textContent = hasRecords
      ? money(knowsCosts ? summary.total_expenses : recordedCosts) : "—";
    $("finance-expenses-label").textContent = knowsCosts || !hasRecords ? "Расходы" : "Записанные расходы";
    $("finance-hourly").textContent = knowsCosts ? money(summary.average_per_hour) : "—";
    const captions = { day: "сегодня", week: "неделя", month: "месяц" };
    $("finance-period-label").textContent = `Чистыми · ${captions[selectedPeriod]}`;

    const details = [];
    if (shifts.total) details.push(`Смены с известными расходами: ${shifts.known} из ${shifts.total}.`);
    if (orders.total) details.push(`Отдельные заказы с известными расходами: ${orders.known} из ${orders.total}.`);
    if (pending) details.push(`Заказы на сверке: ${pending}. Их выручка пока не входит в итог.`);
    const needShifts = shifts.total > shifts.known;
    const needOrderCosts = orders.total > orders.known;
    if (summary.finance_incomplete) {
      const missing = [];
      if (needShifts || needOrderCosts) missing.push("уточнения расходов");
      if (pending) missing.push("сверки заказов");
      if (missing.length) details.push("Чистый доход появится после " + missing.join(" и ") + ".");
    }
    $("finance-cost-coverage").textContent = details.join(" ") || "За этот период ещё нет учтённых записей.";
    const needOrders = needOrderCosts || Boolean(pending);
    $("finance-cost-actions").hidden = !needShifts && !needOrders;
    $("finance-cost-actions").querySelector('[data-cost-tab="shifts"]').hidden = !needShifts;
    $("finance-cost-actions").querySelector('[data-cost-tab="orders"]').hidden = !needOrders;
  }

  $("forecast-retry").addEventListener("click", () => loadDashboard().catch(showError));
  $("finance-retry").addEventListener("click", () => loadDashboard().catch(showError));
  $("finance-cost-actions").addEventListener("click", (event) => {
    const button = event.target.closest("[data-cost-tab]");
    if (button) openFinanceTab(button.dataset.costTab, true);
  });
  document.querySelectorAll("[data-finance-jump]").forEach((button) => {
    button.addEventListener("click", () => openFinanceTab(button.dataset.financeJump));
  });

  function openFinanceTab(tab, review = false) {
    financeTab = tab;
    reviewOrders = tab === "orders" && review;
    renderFinanceTab();
    if (financeTab === "orders") loadScreenshotOrders();
    $("finance-tabs").querySelector('[aria-pressed="true"]')?.focus();
  }

  const plannerEndpoint = (role) => `/api/${role}/shift-planner`;
  const plannerHour = (hour) => String(hour).padStart(2, "0") + ":00";
  const plannerWindow = (window) => `${plannerHour(window.start_hour)}–${plannerHour(window.end_hour)}`;
  let plannerRequest = 0;
  let plannerDistrictsRequest = null;
  let plannerDay = "today";

  function plannerDistricts() {
    if (!plannerDistrictsRequest) {
      plannerDistrictsRequest = fetch("/static/district-centers.json").then(async (response) => {
        if (!response.ok) throw new Error("Справочник районов недоступен.");
        const names = Object.keys((await response.json()).districts || {}).sort((a, b) => a.localeCompare(b, "ru"));
        const select = $("planner-district");
        names.forEach((name) => select.add(new Option(name, name)));
        return names;
      }).catch((error) => {
        plannerDistrictsRequest = null;
        throw error;
      });
    }
    return plannerDistrictsRequest;
  }

  function plannerSummary(plan) {
    const labels = {
      setup: plan.work_type === "taxi" ? "Выбери район начала смены и доступные часы." : "Выбери постоянный район, транспорт и доступные часы.",
      outside_availability: "На этот день доступные часы закончились.",
      no_example_in_availability: "В доступные часы пока нет сопоставимых данных или условных окон.",
      insufficient_history: plan.work_type === "taxi"
        ? "Пока мало сопоставимых смен с известными расходами. Укажи автомобиль в профиле и записывай начало смены, район, часы и расходы."
        : "Смен пока мало для сравнения часов. Сохраняй время начала, район и транспорт.",
      nonpositive_history: "История пока не показывает выигрышного окна.",
    };
    if (labels[plan.status]) return labels[plan.status];
    const nearest = plannerWindow(plan.nearest_window);
    return plan.status === "illustrative_profile"
      ? `${plan.preferences.district} · условное окно ${nearest}. Личных замеров нет.`
      : `${plan.preferences.district} · ближайшее окно по истории ${nearest}.`;
  }

  function plannerHourDetails(slot, plan) {
    const interval = `${plannerHour(slot.hour)}–${plannerHour(slot.hour + 1)}`;
    const orderRate = slot.estimates.orders_per_hour;
    const cashRate = slot.estimates.net_income_per_hour;
    const economicRate = slot.estimates.economic_income_per_hour;
    const details = [];
    if (orderRate) details.push(`${orderRate.value.toLocaleString("ru-RU")} заказа/ч · ${orderRate.days} дн.`);
    if (cashRate) details.push(`${currency.format(cashRate.value)}/ч по записанным расходам · ${cashRate.days} дн.`);
    if (economicRate) details.push(`${currency.format(economicRate.value)}/ч с учтённым износом · ${economicRate.days} дн.`);
    if (plan.work_type === "taxi" && !cashRate) details.push("нет оценки чистого дохода");
    if (!details.length) details.push(slot.is_example ? "условное окно без замеров" : "недостаточно сопоставимых смен");
    if (!slot.available) details.push("время уже прошло или осталось меньше 30 минут");
    if (slot.weather) details.push(`Open-Meteo · ${slot.weather}`);
    return interval + " · " + details.join(" · ");
  }

  function renderPlannerHours(plan) {
    const results = $("planner-results");
    results.hidden = !plan.preferences;
    if (results.hidden) return;
    $("planner-date").textContent = plan.date.split("-").reverse().join(".") + " · Москва";
    $("planner-windows").textContent = plan.windows.length
      ? (plan.status === "illustrative_profile" ? "Условные окна: " : "Близкие окна по истории: ")
        + plan.windows.map(plannerWindow).join(", ") : "Нет окна для рекомендации.";
    const context = [];
    if (plan.context?.poi_food_present) {
      context.push("OpenStreetMap отмечает заведения в районе. Университет и заведения помогают описать район, но не измеряют спрос.");
    }
    if (!plan.hours.some((slot) => slot.weather)) context.push("На эти часы нет доступного прогноза погоды.");
    const contextLine = $("planner-context");
    contextLine.textContent = context.join(" ");
    if (plan.context?.events?.length) {
      contextLine.append(" Рядом по афише · ");
      plan.context.events.forEach((event, index) => {
        if (index) contextLine.append(", ");
        const link = document.createElement("a");
        link.href = event.source_url;
        link.target = "_blank";
        link.rel = "noopener";
        link.textContent = `${event.title} (${event.start.slice(11, 16)})`;
        contextLine.append(link);
      });
      contextLine.append(". Афиша приводится как контекст.");
    }
    $("planner-source").textContent = (plan.confidence === "low" ? "Уверенность низкая. " : "История ограничена. ")
      + "История — начало смен в пределах 90 минут, тот же район, транспорт и тип дня. "
      + "Ставки относятся ко всей смене. Нужно не менее 4 дней и 8 часов, включая 2 недавних дня. "
      + (plan.work_type === "taxi"
        ? "Окна сравниваем по чистому доходу только при наличии известной суммы расходов и двух непересекающихся диапазонов начала смен. Износ показан отдельно, если внесён. Это история, не гарантия заработка. Погода и афиша — справка."
        : "Штриховка обозначает условные окна обеда или вечера. Погода и афиша служат справкой.");
    const container = $("planner-hours");
    container.replaceChildren();
    const metric = plan.metric || (plan.work_type === "taxi" && plan.hours.some((slot) => slot.estimates.net_income_per_hour)
      ? "net_income_per_hour" : plan.hours.some((slot) => slot.estimates.orders_per_hour)
      ? "orders_per_hour" : "net_income_per_hour");
    $("planner-chart-label").textContent = metric === "orders_per_hour" ? "Заказы в час по истории" : "Чистый доход в час по учтённым расходам";
    const max = Math.max(1, ...plan.hours.map((slot) => slot.estimates[metric]?.value || 0));
    const selectSlot = (slot, button) => {
      container.querySelectorAll("button").forEach((entry) => entry.setAttribute("aria-pressed", String(entry === button)));
      $("planner-hour-details").textContent = plannerHourDetails(slot, plan);
    };
    plan.hours.forEach((slot) => {
      const button = document.createElement("button");
      const bar = document.createElement("span");
      const label = document.createElement("span");
      const estimate = slot.estimates[metric];
      button.type = "button";
      button.className = `planner-hour${slot.is_peak ? " is-peak" : ""}${slot.available ? "" : " is-past"}`;
      button.setAttribute("aria-label", plannerHourDetails(slot, plan));
      button.setAttribute("aria-pressed", "false");
      bar.className = `planner-bar${estimate ? " measured" : slot.is_example ? " example" : ""}`;
      bar.style.setProperty("--planner-bar-height",
        estimate ? `${Math.max(3, Math.round(32 * Math.max(0, estimate.value) / max))}px` : slot.is_example ? "18px" : "3px");
      bar.setAttribute("aria-hidden", "true");
      label.textContent = plannerHour(slot.hour);
      button.append(bar, label);
      button.addEventListener("click", () => selectSlot(slot, button));
      container.append(button);
    });
    const initial = plan.hours.findIndex((slot) => slot.is_peak);
    const available = plan.hours.findIndex((slot) => slot.available);
    const index = initial >= 0 ? initial : Math.max(available, 0);
    if (plan.hours[index]) selectSlot(plan.hours[index], container.children[index]);
  }

  async function loadShiftPlanner(day = "today", details = false) {
    const request = ++plannerRequest;
    const role = workType;
    if (!["courier", "taxi"].includes(role) || !hasTelegramAuth) {
      $("courier-planner-card").hidden = true;
      return;
    }
    const path = `${plannerEndpoint(role)}?day=${day}`;
    if (details) {
      $("planner-summary").textContent = "Сравниваем часы…";
      $("planner-results").hidden = true;
    }
    try {
      const plan = await (await api(path)).json();
      if (request !== plannerRequest || workType !== role || plan.work_type !== role) return;
      const summary = plannerSummary(plan);
      $("courier-planner-card").hidden = false;
      if (day === "today") {
        const badges = { setup: "Настройка", now: "Можно выйти сейчас", wait: "Подождать", plan: "Запланировать", none: "Нет сигнала" };
        $("planner-card-summary").textContent = summary;
        $("planner-card-badge").textContent = badges[plan.decision];
      }
      if (!details) return;
      $("planner-summary").textContent = summary;
      $("planner-today").setAttribute("aria-pressed", String(day === "today"));
      $("planner-tomorrow").setAttribute("aria-pressed", String(day === "tomorrow"));
      if (!plan.preferences) $("planner-settings").open = true;
      renderPlannerHours(plan);
      await plannerDistricts();
      if (request !== plannerRequest || workType !== role) return;
      const prefs = plan.preferences;
      $("planner-district").value = prefs?.district || "";
      for (const option of $("planner-vehicle").options) {
        option.disabled = role === "taxi" && option.value !== "car";
        option.hidden = option.disabled;
      }
      $("planner-vehicle").value = role === "taxi" ? "car" : prefs?.vehicle_type || plan.default_vehicle || "";
      $("planner-start").value = prefs?.start_hour ?? "9";
      $("planner-end").value = prefs?.end_hour ?? "22";
    } catch (error) {
      if (request !== plannerRequest || workType !== role) return;
      if (!details) {
        $("courier-planner-card").hidden = error.status === 404 || error.status === 403;
        $("planner-card-summary").textContent = "План временно недоступен.";
      } else {
        $("planner-summary").textContent = "Не удалось загрузить план. Попробуй ещё раз.";
      }
    }
  }

  for (let hour = 0; hour <= 24; hour++) {
    if (hour < 24) $("planner-start").add(new Option(plannerHour(hour), hour));
    if (hour > 0) $("planner-end").add(new Option(plannerHour(hour), hour));
  }
  for (const day of ["today", "tomorrow"]) {
    $(`planner-${day}`).addEventListener("click", () => {
      plannerDay = day;
      loadShiftPlanner(day, true);
    });
  }
  $("planner-location").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    const message = $("planner-form-message");
    button.disabled = true;
    try {
      await plannerDistricts();
      const district = await localDistrictFromLocation((status) => { message.textContent = status; });
      $("planner-district").value = district;
      message.textContent = "Район выбран. Сохрани его, если планируешь работать здесь.";
    } catch (error) { message.textContent = error.message; }
    finally { button.disabled = false; }
  });
  $("planner-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const message = $("planner-form-message");
    const button = event.currentTarget.querySelector('[type="submit"]');
    const role = workType;
    const payload = { district: $("planner-district").value, vehicle_type: role === "taxi" ? "car" : $("planner-vehicle").value,
      start_hour: Number($("planner-start").value), end_hour: Number($("planner-end").value) };
    if (payload.start_hour >= payload.end_hour) {
      message.textContent = "Укажи промежуток в пределах одного дня.";
      return;
    }
    button.disabled = true;
    message.textContent = "";
    try {
      await api(plannerEndpoint(role), { method: "PUT", body: JSON.stringify(payload) });
      if (workType !== role) return;
      dirtyForms.delete(button.form);
      $("planner-settings").open = false;
      if (plannerDay !== "today") await loadShiftPlanner();
      await loadShiftPlanner(plannerDay, true);
    } catch (error) { message.textContent = error.message; }
    finally { button.disabled = false; }
  });

  let overviewRequest = 0;
  let lastOverview = null;
  let overviewFailed = false;

  function incomeSplit(gross, costs) {
    if (!Number.isSafeInteger(gross) || gross < 0 || !Number.isSafeInteger(costs) || costs < 0) return null;
    if (costs > gross) return { loss: (costs - gross) / 100 };
    if (!gross) return null;
    return { retained: (gross - costs) / gross * 100 };
  }

  function renderIncomeSplit(node, gross, costs, complete) {
    const split = complete && incomeSplit(gross, costs);
    node.hidden = !split;
    node.replaceChildren();
    if (!split) return;
    if (split.loss) {
      node.textContent = "Расходы выше выручки на " + orderCurrency.format(split.loss);
      return;
    }
    const pct = split.retained;
    const label = pct > 0 && pct < 0.1 ? "< 0,1" : pct > 99.9 && pct < 100 ? "> 99,9"
      : pct.toLocaleString("ru-RU", {maximumFractionDigits: 1});
    const track = document.createElement("span");
    track.className = "income-track";
    track.setAttribute("aria-hidden", "true");
    track.style.setProperty("--kept", pct + "%");
    node.append("Осталось " + label + "% выручки", track);
  }

  function myShiftNextAction(active, totals) {
    if (active) return { label: "Завершить текущую смену", action: "complete" };
    if (totals?.pending_orders) return { label: "Сверить заказы со сменами", action: "orders" };
    if (totals?.unknown_order_costs) return { label: "Уточнить расходы по заказам", action: "orders" };
    if (totals?.unknown_expense_records) return { label: "Уточнить расходы по сменам", action: "edit-shifts" };
    if (totals?.records) return { label: "Открыть финансы", action: "diary" };
    return { label: "Рассчитать заказ", action: "estimate" };
  }

  function renderMyShift() {
    const totals = lastOverview?.today;
    $("my-shift-status").textContent = activeShift
      ? activeShift.status === "paused" ? "На паузе" : "Идёт" : "Таймер выключен";
    const empty = totals && !totals.records && !totals.pending_orders && !activeShift;
    $("my-shift-today").classList.toggle("no-records", Boolean(empty));
    const money = (value) => value == null ? "—" : orderCurrency.format(value);
    $("today-gross").textContent = money(totals?.gross);
    $("today-expenses").textContent = money(totals?.expenses);
    $("today-net").textContent = money(totals?.net);
    $("today-net").classList.toggle("negative", totals?.net < 0);
    $("my-shift-today").classList.toggle("no-income", totals?.net == null);
    renderIncomeSplit($("today-split"), Math.round(totals?.gross * 100), Math.round(totals?.expenses * 100),
      [totals?.gross, totals?.expenses, totals?.net].every(Number.isFinite));
    $("my-shift-finance-note").textContent = totals?.pending_orders
      ? "Есть заказы, которые нужно сверить со сменой."
      : totals?.unknown_expense_records ? "Чистый доход пока неизвестен. Уточни расходы."
        : totals?.records ? ""
          : lastOverview ? empty
            ? "Сегодня ещё нет записей. Узнай, сколько останется после расходов."
            : "Сегодня ещё нет подтверждённых записей." : "Сегодняшние итоги появятся после загрузки.";
    $("today-retry").hidden = !overviewFailed;
    if (overviewFailed) {
      $("my-shift-finance-note").textContent = "Итоги не загрузились. Можно добавить заказ вручную.";
    }
    const goal = lastOverview?.week_goal;
    $("my-shift-goal").textContent = goal?.target
      ? goal.net == null ? "Прогресс недельной цели появится после подтверждения расходов."
        : "Цель недели · " + nullableMoney(goal.net) + " из " + currency.format(goal.target) : "";
    const action = myShiftNextAction(activeShift, totals);
    $("my-shift-next").textContent = hasTelegramAuth ? action.label : "Открыть MOVENTA в Telegram";
    $("my-shift-next").dataset.action = action.action;
  }

  $("my-shift-next").addEventListener("click", () => {
    if (!hasTelegramAuth) return showError({status: 401});
    const action = $("my-shift-next").dataset.action;
    if (action === "estimate") openEstimator();
    else if (action === "complete") openActiveShiftForCompletion();
    else if (action === "orders" || action === "edit-shifts") {
      if (!setView("diary")) return;
      if (period !== "day") setPeriod("day");
      openFinanceTab(action === "orders" ? "orders" : "shifts", true);
    }
    else if (action === "diary" && setView("diary")) openFinanceTab("summary");
    else openManualShift();
  });

  function renderWeeklyComparison(info) {
    const list = $("my-week-metrics");
    list.replaceChildren();
    const current = info.current_week;
    const previous = info.previous_week;
    const comparison = info.shift_comparison;
    const note = $("my-week-note");
    const number = (value) => value.toLocaleString("ru-RU");
    function addMetric(label, value) {
      const name = document.createElement("dt");
      const detail = document.createElement("dd");
      name.textContent = label;
      detail.textContent = value;
      list.append(name, detail);
    }

    if (!current.shifts && !previous.shifts) {
      note.textContent = "Запиши завершённую смену, чтобы начать собирать историю. Укажи район, часы и расходы. Если расходов не было, отметь это явно.";
      return;
    }

    note.textContent = "Последние 7 завершившихся дней и предыдущие 7 по московскому времени. Смены, время и заказы за оба периода.";
    const values = [
      ["Смены", current.shifts, previous.shifts, number],
      ["Рабочее время", current.hours, previous.hours, (value) => number(value) + " ч"],
      [workType === "taxi" ? "Поездки" : "Заказы", current.orders, previous.orders, number],
    ];
    values.forEach(([label, latest, before, format]) => {
      const value = latest == null ? "Нет данных" : format(latest);
      addMetric(label, before == null ? value : value + " · ранее " + format(before));
    });

    if (!comparison || comparison.status === "profile_transport_required") {
      addMetric("Чистый доход в час", "Укажи транспорт в профиле для личного сравнения.");
      return;
    }

    const recent = comparison.current_week;
    const earlier = comparison.previous_week;
    addMetric("Сопоставимые смены", number(recent.shifts) + " · ранее " + number(earlier.shifts));
    if (comparison.status === "comparable") {
      const cash = (value) => orderCurrency.format(value) + "/ч";
      addMetric("Чистый доход в час", cash(recent.net_per_hour) + " · ранее " + cash(earlier.net_per_hour));
      addMetric("Часы в сравнении", number(recent.hours) + " · ранее " + number(earlier.hours));
      note.textContent += " Район для расчёта ставки — " + comparison.district
        + ". Учитываем смены на выбранном транспорте. Явные паузы таймера исключены из времени.";
    } else {
      addMetric("Чистый доход в час", "Пока мало сопоставимых смен.");
      note.textContent += " Для сравнения запиши смены в одном районе Москвы на выбранном транспорте минимум за два разных дня в каждом периоде. Укажи часы и расходы, включая нулевые.";
    }
  }

  function renderWeeklyDiary(diary, message = "Загружаем записи…") {
    const card = $("weekly-diary-title").closest(".weekly-diary");
    const label = $("weekly-diary-progress-text");
    const bar = $("weekly-diary-progress");
    const note = $("weekly-diary-note");
    const previous = $("weekly-diary-previous");
    const overview = $("overview-weekly-diary");
    card.classList.toggle("weekly-diary-earned", Boolean(diary?.current.earned));
    bar.hidden = note.hidden = !diary;
    previous.hidden = !diary?.previous.earned;
    if (!diary) {
      label.textContent = message;
      overview.textContent = "Дневник недели";
      return;
    }

    const current = diary.current;
    bar.max = diary.target;
    bar.value = Math.min(current.days, diary.target);
    const progress = bar.value + " из " + diary.target + " дней";
    label.textContent = current.earned ? "Знак «Дневник собран»" : progress;
    overview.textContent = current.earned ? "Дневник недели собран" : "Дневник недели · " + progress;
    note.textContent = current.earned
      ? "По записям с известными расходами: " + orderCurrency.format(current.recorded_net)
        + " после расходов. Учтено дней: " + current.days + "."
      : "Запиши смены или заказы в разные дни и укажи расходы, даже если они нулевые. Неделя считается с понедельника по Москве.";
    previous.textContent = diary.previous.earned ? "Прошлая неделя · «Дневник собран»" : "";
  }

  $("today-retry").addEventListener("click", loadOverviewInsights);

  async function loadOverviewInsights() {
    if (!hasTelegramAuth) {
      renderMyShift();
      $("my-week-note").textContent = "Открой MOVENTA в Telegram, чтобы увидеть свои смены.";
      renderWeeklyDiary(null, "Открой MOVENTA в Telegram, чтобы увидеть свой дневник.");
      return;
    }
    const request = ++overviewRequest;
    $("today-retry").disabled = true;
    $("today-retry").textContent = "Обновляем…";
    const role = workType;
    try {
      const result = await (await api("/api/overview/insights?work_type=" + encodeURIComponent(role))).json();
      if (request !== overviewRequest || workType !== role) return;
      overviewFailed = false;
      lastOverview = result;
      renderMyShift();
      renderWeeklyComparison(result);
      renderWeeklyDiary(result.weekly_diary, "Дневник недели пока недоступен.");
    } catch (error) {
      if (request !== overviewRequest || workType !== role) return;
      // An earlier day or an order total from before an edit is not a current balance.
      overviewFailed = true;
      lastOverview = null;
      renderMyShift();
      $("my-week-metrics").replaceChildren();
      $("my-week-note").textContent = "Недельная сводка недоступна. Обнови итоги на Обзоре.";
      renderWeeklyDiary(null, "Не удалось обновить дневник. Открой раздел позже.");
    } finally {
      if (request === overviewRequest) {
        $("today-retry").disabled = false;
        $("today-retry").textContent = "Обновить итоги";
      }
    }
  }

  function openRequestedTool() {
    const entry = new URLSearchParams(window.location.search).get("open");
    if (entry === "estimate") openEstimator();
    else if (entry === "ocr" && setView("privacy")) {
      $("privacy-ocr").focus();
      $("privacy-ocr").scrollIntoView({block: "start"});
    } else if (entry === "order") setView("order");
    else if (entry === "orderlist" || entry === "orderlist_missing_pickup") {
      showMissingPickup = entry === "orderlist_missing_pickup";
      setView("orderlist");
    }
    const candidateId = new URLSearchParams(window.location.search).get("order_candidate");
    if (/^[1-9][0-9]{0,15}$/.test(candidateId || "")) {
      openOrderCandidate(candidateId).catch((error) => {
        $("order-editor-message").textContent = error.status === 403
          ? "Проверь согласие на OCR в разделе «Правовая информация»." : "Черновик заказа недоступен.";
      });
    }
  }

  function loadHomePanels() {
    loadRewards();
    loadJourney();
    renderMyShift();
    loadOverviewInsights();
    openRequestedTool();
    loadActiveShift().catch(() => {
      if (!activeShift) $("my-shift-status").textContent = "Статус недоступен";
    });
    loadDashboard().catch(showError);
  }

  function calculateIncomeRates(net, minutes, distance) {
    if (!Number.isFinite(net)) return { rate: null, perKm: null };
    const hourly = Number.isFinite(minutes) && minutes > 0 ? net * 60 / minutes : NaN;
    const perKm = Number.isFinite(distance) && distance > 0 ? net / distance : NaN;
    return {
      rate: Number.isFinite(hourly) ? hourly : null,
      perKm: Number.isFinite(perKm) ? perKm : null,
    };
  }

  function calculateOffer(payout, expenses, minutes, distance, target) {
    if (!Number.isFinite(payout) || payout < 0) return null;
    const net = Number.isFinite(expenses) && expenses >= 0
      ? (Math.round(payout * 100) - Math.round(expenses * 100)) / 100 : null;
    const { rate, perKm } = calculateIncomeRates(net, minutes, distance);
    return {
      net, rate, perKm,
      reachesTarget: rate !== null && Number.isFinite(target) && target >= 0
        ? Math.round(net * 100) * 60 >= Math.round(target * 100) * minutes : null,
    };
  }

  function offerMinimum(target, minutes, costs) {
    return Math.ceil(Math.round(target * 100) * minutes / 60) + Math.round(costs * 100);
  }

  $("offer-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const input = (name) => $(name).valueAsNumber;
    const result = calculateOffer(input("offer-payout"), input("offer-costs"), input("offer-minutes"),
      input("offer-distance"), input("offer-target"));
    if (!result) return;
    $("offer-output").hidden = false;
    $("offer-zero").hidden = result.net !== null;
    $("offer-wait").hidden = result.rate == null;
    $("offer-scenario").textContent = "";
    $("offer-wait").querySelectorAll("button").forEach(button => button.setAttribute("aria-pressed", "false"));
    $("offer-net").textContent = result.net == null ? "Расходы неизвестны" : orderCurrency.format(result.net);
    $("offer-net").classList.toggle("negative", result.net < 0);
    $("offer-rate").parentElement.classList.toggle("negative", result.net < 0);
    $("offer-rate").textContent = result.rate == null ? "" : orderCurrency.format(result.rate) + "/ч";
    $("offer-km").textContent = result.perKm == null ? "" : orderCurrency.format(result.perKm) + "/км";
    const notes = [];
    if (result.net === null) notes.push("Введи расходы. Если их не было, укажи 0.");
    else if (result.rate == null) notes.push("Добавь минуты с ожиданием для расчёта за час.");
    if (result.reachesTarget != null) {
      const minimum = offerMinimum(input("offer-target"), input("offer-minutes"), input("offer-costs"));
      notes.push("При " + input("offer-minutes") + " мин для цели нужно от " + orderCurrency.format(minimum / 100)
        + (result.reachesTarget ? ". Минимум достигнут." : ". Не хватает " + orderCurrency.format(
          (minimum - Math.round(input("offer-payout") * 100)) / 100) + "."));
    }
    notes.push("Оценка без записи в историю.");
    $("offer-result").textContent = notes.join(" ");
    $("offer-output").scrollIntoView({ block: "nearest" });
  });
  $("offer-form").addEventListener("input", () => { $("offer-output").hidden = true; });

  $("offer-zero").addEventListener("click", () => {
    if ($("offer-output").hidden || $("offer-costs").value !== "") return;
    $("offer-costs").value = "0";
    $("offer-form").requestSubmit();
    $("offer-costs").focus({ preventScroll: true });
  });

  $("offer-wait").addEventListener("click", event => {
    const button = event.target.closest("[data-extra]");
    if (!button || $("offer-output").hidden || $("offer-wait").hidden) return;
    const minutes = $("offer-minutes").valueAsNumber + Number(button.dataset.extra);
    const costs = $("offer-costs").valueAsNumber;
    const target = $("offer-target").valueAsNumber;
    const result = calculateOffer($("offer-payout").valueAsNumber, costs, minutes, NaN, target);
    if (result?.rate == null) return;
    $("offer-wait").querySelectorAll("button").forEach(item => item.setAttribute("aria-pressed", String(item === button)));
    $("offer-scenario").textContent = minutes + " мин всего · " + orderCurrency.format(result.rate)
      + "/ч при тех же расходах." + (result.reachesTarget == null ? ""
        : " Для цели нужна выплата от " + orderCurrency.format(offerMinimum(target, minutes, costs) / 100) + ".");
  });

  function openEstimator() {
    const calculator = $("offer-calculator");
    calculator.open = true;
    calculator.scrollIntoView({ block: "start" });
    $("offer-payout").focus({ preventScroll: true });
  }

  function clearEstimate() {
    $("offer-form").reset();
    $("offer-output").hidden = true;
    $("offer-calculator").open = false;
    for (const id of ["offer-net", "offer-rate", "offer-km", "offer-result", "offer-scenario"]) $(id).textContent = "";
  }

  $("offer-transfer").addEventListener("click", () => {
    if (!hasTelegramAuth) return showError({status: 401});
    if ($("offer-output").hidden || !$("offer-form").reportValidity() || orderEditor.busy) return;
    if (orderEditor.mode !== "manual" || dirtyForms.has(orderForm)
        || ["order-gross", "order-cost", "order-distance", "order-started", "order-completed"].some((id) => $(id).value)) {
      if (setView("order")) showToast("Сначала заверши открытую запись. Расчёт остался на Обзоре.");
      return;
    }
    if (!setView("order")) return;
    prepareOrderEditor("manual");
    orderEditor.fromEstimate = true;
    $("order-gross").value = $("offer-payout").value;
    $("order-cost").value = $("offer-costs").value;
    $("order-distance").value = $("offer-distance").value;
    $("order-editor-message").textContent = "Проверь фактическую выплату, расходы и путь. Время начала и окончания укажи по факту.";
    dirtyForms.add(orderForm);
  });

  // Fixed public copy. Never share the current URL, identity, draft, or calculator inputs.
  function inviteColleague() {
    const link = "https://t.me/taxi_forecast_msk_bot?start=estimate";
    const text = "Сколько остаётся с заказа после расходов? В MOVENTA можно бесплатно посчитать ₽/ч и ₽/км для такси и доставки.";
    const share = "https://t.me/share/url?" + new URLSearchParams({ url: link, text });
    try {
      if (typeof tg?.openTelegramLink === "function") return tg.openTelegramLink(share);
    } catch { /* Older Telegram clients can open the same share sheet via a link. */ }
    window.open(share, "_blank", "noopener,noreferrer");
  }
  document.querySelectorAll("[data-invite]").forEach((button) => button.addEventListener("click", inviteColleague));

  let financeScope = null;

  async function loadDashboard() {
    const request = ++dashboardRequest;
    const query = new URLSearchParams({ work_type: workType, period });
    const scope = query.toString();
    $("finance-retry").hidden = true;
    if (financeScope !== scope) {
      financeScope = null;
      for (const id of ["finance-net", "finance-gross", "finance-expenses", "finance-hourly"]) $(id).textContent = "—";
      $("finance-period-label").textContent = "Чистый доход";
      $("finance-expenses-label").textContent = "Расходы";
      $("finance-cost-coverage").textContent = "Обновляем финансы…";
      $("finance-cost-actions").hidden = true;
      $("finance-chart").replaceChildren();
      $("finance-preview").replaceChildren();
      $("recent-shifts").replaceChildren();
      $("shift-history").replaceChildren();
    }
    let data;
    try {
      data = await (await api(`/api/dashboard?${query}`)).json();
    } catch (error) {
      if (request !== dashboardRequest) return;
      $("finance-cost-coverage").textContent = financeScope === scope
        ? "Не удалось обновить финансы. Показаны загруженные данные."
        : "Финансы не загрузились.";
      $("finance-retry").hidden = false;
      if (!currentForecast && hasPlanFeature("map")) {
        $("forecast-note").textContent = "Прогноз не загрузился. Повтори запрос.";
        $("forecast-retry").hidden = false;
      }
      throw error;
    }
    if (request !== dashboardRequest) return;
    financeScope = scope;
    $("forecast-retry").hidden = true;
    if (shell.dataset.activeView === "overview") loadShiftPlanner();
    renderFinancialSummary(data);
    $("gross-income").textContent = orderCurrency.format(data.summary.gross_income + data.summary.tips);
    $("screenshot-order-income").textContent = orderCurrency.format(
      data.summary.screenshot_order_income || 0,
    );
    $("screenshot-order-income").title = `${
      data.summary.screenshot_order_count || 0
    } заказов в истории, включая суммы, уже учтённые в сменах`;
    $("total-expenses").textContent = nullableMoney(data.summary.total_expenses);
    $("hours-worked").textContent = `${data.summary.hours_worked} ч`;
    $("economic-profit").textContent = nullableMoney(data.summary.economic_profit);
    $("expenses-per-km").textContent = nullableMoney(data.summary.expenses_per_km, "/км");
    $("average-check").textContent = nullableMoney(data.summary.average_check);
    $("average-order-duration").textContent = data.summary.average_order_duration_minutes != null
      ? `${data.summary.average_order_duration_minutes} мин`
      : "—";
    $("courier-shift-insights").hidden = workType !== "courier" || !hasPlanFeature("advanced_analytics");
    $("duration-basis").textContent = data.summary.duration_measured ? "По времени заказов"
      : data.summary.average_order_duration_minutes != null ? "На заказ с простоями" : "Время на заказ";
    if (workType === "courier") {
      const insights = data.summary.courier_insights || {};
      $("courier-net-hour").textContent = insights.recorded_net_per_hour === null
        || insights.recorded_net_per_hour === undefined
        ? "—"
        : `${currency.format(insights.recorded_net_per_hour)}/ч`;
      $("courier-orders-hour").textContent = insights.orders_per_hour === null
        || insights.orders_per_hour === undefined
        ? "—"
        : `${insights.orders_per_hour} · ${insights.known_order_shifts} смен`;
      $("courier-net-order").textContent = insights.recorded_net_per_order === null
        || insights.recorded_net_per_order === undefined
        ? "—"
        : currency.format(insights.recorded_net_per_order);
      $("courier-distance-cost").textContent = `${data.summary.distance_complete ? insights.distance_km + " км" : "Пробег неполный"} · ${
        insights.cash_expenses_per_km === null
          || insights.cash_expenses_per_km === undefined
          ? "расходы/км —"
          : `${currency.format(insights.cash_expenses_per_km)}/км`
      }`;
    }
    const comparison = $("period-comparison");
    const hourlyChange = data.summary.hourly_income_change;
    if (hourlyChange !== null && hourlyChange !== undefined) {
      comparison.textContent = `${hourlyChange >= 0 ? "+" : "−"}${currency.format(Math.abs(hourlyChange))}/ч к предыдущему периоду · учтено ${data.summary.hours_worked} ч против ${data.summary.previous_period_hours_worked} ч`;
      comparison.classList.toggle("positive", hourlyChange >= 0);
      comparison.classList.toggle("negative", hourlyChange < 0);
    } else if (data.summary.finance_incomplete) {
      comparison.textContent = "Сравнение за час появится после уточнения расходов и сверки заказов";
      comparison.classList.remove("positive", "negative");
    } else if (data.summary.hours_worked <= 0) {
      comparison.textContent = "Укажи часы смен, чтобы сравнить чистый доход за час";
      comparison.classList.remove("positive", "negative");
    } else if (data.summary.previous_period_shifts) {
      comparison.textContent = "Для сравнения нужны подтверждённые расходы и рабочие часы в обоих периодах";
      comparison.classList.remove("positive", "negative");
    } else {
      comparison.textContent = "Пока нет данных за предыдущий период для сравнения";
      comparison.classList.remove("positive", "negative");
    }
    const weeklyGoal = data.weekly_goal;
    const weeklyTarget = Number(weeklyGoal.target) || 0;
    const weeklyNet = weeklyGoal.net_income;
    const goalProgress = weeklyTarget > 0 && weeklyNet !== null
      ? Math.max(0, Math.min(100, weeklyNet / weeklyTarget * 100))
      : 0;
    $("weekly-goal-title").textContent = weeklyTarget > 0
      ? `${nullableMoney(weeklyNet)} из ${currency.format(weeklyTarget)}`
      : "Цель не задана";
    $("weekly-goal-progress").style.width = `${goalProgress}%`;
    $("weekly-goal-caption").textContent = weeklyTarget > 0
      ? weeklyNet === null ? "Уточни расходы и сверку заказов." : weeklyNet >= weeklyTarget
        ? "Цель недели достигнута — отличная работа!"
        : `До цели осталось ${currency.format(weeklyTarget - weeklyNet)}.`
      : "Укажи цель в профиле — приложение покажет прогресс.";
    renderChart(data.summary.chart);
    renderChart(data.summary.chart, $("finance-chart"));
    renderWeekdayEfficiency(data.summary.weekday_efficiency || []);
    renderExpenseBreakdown(data.summary.expenses, data.summary.economic_expenses);
    renderCourierOcrObservations("courier-ocr-observations", data.courier_order_demand);
    renderCourierOcrObservations("courier-ocr-order-stats", data.courier_order_demand);
    const showMapObservations = workType === "courier" && Boolean(data.forecast);
    renderCourierOcrObservations("map-courier-observations",
      showMapObservations ? data.courier_order_demand : [], showMapObservations);
    renderRecommendations(data.forecast);
    renderFinancePreview(data.summary.recent_shifts);
    renderShifts($("recent-shifts"), data.summary.recent_shifts, "За этот период смен ещё нет. Добавь первую в разделе «Смена».", true);
    renderShifts(
      $("shift-history"),
      data.summary.recent_shifts,
      "За выбранный период смен ещё нет.",
      true,
    );
    ++marketRequest;
    renderDistricts(data.district_groups);
    await loadDriverReports();
  }

  function plural(count, one, few, many) {
    const lastTwo = count % 100;
    const last = count % 10;
    if (lastTwo >= 11 && lastTwo <= 14) return many;
    if (last === 1) return one;
    if (last >= 2 && last <= 4) return few;
    return many;
  }

  document.querySelectorAll(".nav-button").forEach((button) => {
    button.addEventListener("click", () => setView(button.dataset.view));
  });
  document.querySelector('[data-open-view="forecast"]')?.addEventListener("click", () => {
    if (hasTelegramAuth) api("/api/activity/recommendation", { method: "POST" }).catch(() => {});
  });
  document.querySelectorAll("[data-open-view]").forEach((button) => {
    button.addEventListener("click", () => button.dataset.openView === "shifts" ? openManualShift() : setView(button.dataset.openView));
  });
  document.querySelectorAll("[data-work-type]").forEach((button) => {
    button.addEventListener("click", () => setWorkType(button.dataset.workType));
  });
  $("profile-work-type").addEventListener("change", (event) => {
    setWorkType(event.currentTarget.value);
  });
  $("add-direction-button").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    const direction = availableWorkTypes.includes("taxi") ? "courier" : "taxi";
    button.disabled = true;
    try {
      const response = await api("/api/profile/directions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ work_type: direction }),
      });
      availableWorkTypes = (await response.json()).directions;
      updateWorkTypeButtons();
      if (await setWorkType(direction)) showToast("Направление добавлено.");
    } catch (error) {
      showError(error);
    } finally {
      button.disabled = false;
    }
  });
  document.querySelectorAll(".period-button").forEach((button) => {
    button.addEventListener("click", () => setPeriod(button.dataset.period));
  });
  $("refresh").addEventListener("click", () => {
    if (hasTelegramAuth) {
      loadDashboard().catch(showError);
    } else {
      showError({ status: 401 });
    }
  });
  $("district-search").addEventListener("input", applyDistrictSearch);
  $("shift-form").addEventListener("input", updateShiftPreview);
  $("cancel-shift-edit").addEventListener("click", () => {
    const form = $("shift-form");
    const selectedDistrict = $("shift-district").value;
    form.reset();
    dirtyForms.delete(form);
    syncShiftHoursInput();
    setWorkDate();
    resetShiftEditMode();
    $("shift-district").value = selectedDistrict;
    $("shift-message").textContent = "";
    updateShiftPreview();
  });
  $("refresh-reports").addEventListener("click", () => {
    loadDriverReports().catch(showError);
  });
  $("admin-refresh").addEventListener("click", () => {
    loadAdminPanel().catch((error) => {
      $("admin-message").textContent = error.message || "Не удалось обновить данные.";
    });
  });
  $("admin-users-search").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    $("admin-message").textContent = "";
    try {
      const users = await loadAdminUsers(form.elements.user_id.value.trim());
      renderAdminUsers(users);
      $("admin-message").textContent = users.length
        ? `Найдено пользователей: ${users.length}.`
        : "Пользователь не найден.";
    } catch (error) {
      $("admin-message").textContent = error.message || "Не удалось найти пользователя.";
    } finally {
      button.disabled = false;
    }
  });
  $("admin-users-reset").addEventListener("click", async () => {
    const form = $("admin-users-search");
    form.elements.user_id.value = "";
    $("admin-message").textContent = "";
    try {
      const users = await loadAdminUsers();
      renderAdminUsers(users);
    } catch (error) {
      $("admin-message").textContent = error.message || "Не удалось загрузить пользователей.";
    }
  });
  $("admin-users-list").addEventListener("submit", async (event) => {
    const form = event.target.closest("form[data-admin-user-status]");
    if (!form) return;
    event.preventDefault();
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    $("admin-message").textContent = "";
    try {
      const response = await fetch(
        `/api/admin/users/${encodeURIComponent(form.dataset.userId)}`,
        {
          method: "PATCH",
          headers: { ...headers, "Content-Type": "application/json" },
          body: JSON.stringify({
            is_active: form.dataset.isActive === "true",
            reason: form.elements.reason.value.trim(),
          }),
        },
      );
      if (!response.ok) {
        throw new Error((await response.text()) || "Не удалось изменить доступ.");
      }
      const userId = $("admin-users-search").elements.user_id.value.trim();
      renderAdminUsers(await loadAdminUsers(userId));
      $("admin-message").textContent = "Доступ пользователя обновлён.";
    } catch (error) {
      $("admin-message").textContent = error.message || "Не удалось изменить доступ.";
    } finally {
      button.disabled = false;
    }
  });
  $("admin-news-category-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    $("admin-message").textContent = "";
    try {
      await saveAdminNewsAction({
        action: "upsert_category",
        slug: form.elements.slug.value.trim(),
        title: form.elements.title.value.trim(),
        audience: form.elements.audience.value,
        sort_order: Number(form.elements.sort_order.value),
        active: form.elements.active.checked,
      });
      form.reset();
      $("admin-message").textContent = "Категория сохранена.";
      await loadAdminPanel();
    } catch (error) {
      $("admin-message").textContent = error.message || "Не удалось сохранить категорию.";
    } finally {
      button.disabled = false;
    }
  });
  $("admin-news-categories").addEventListener("click", (event) => {
    const categoryButton = event.target.closest("button[data-edit-news-category]");
    if (!categoryButton) return;
    const form = $("admin-news-category-form");
    form.elements.slug.value = categoryButton.dataset.editNewsCategory;
    form.elements.title.value = categoryButton.dataset.title;
    form.elements.audience.value = categoryButton.dataset.audience;
    form.elements.sort_order.value = categoryButton.dataset.sortOrder;
    form.elements.active.checked = categoryButton.dataset.active === "true";
    form.scrollIntoView({ behavior: "smooth", block: "center" });
    form.elements.title.focus();
  });
  $("admin-news-post-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    $("admin-message").textContent = "";
    try {
      const relevantProfiles = ["taxi", "courier"].filter((profile) =>
        form.elements[profile].checked
      );
      await saveAdminNewsAction({
        action: "create_post",
        kind: form.elements.kind.value,
        title: form.elements.title.value.trim(),
        summary: form.elements.summary.value.trim(),
        body: form.elements.body.value.trim(),
        category_slug: form.elements.category_slug.value,
        source_name: form.elements.source_name.value.trim(),
        source_url: form.elements.source_url.value.trim(),
        image_url: form.elements.image_url.value.trim(),
        relevant_profiles: relevantProfiles,
        publish: form.elements.publish.checked,
      });
      form.reset();
      $("admin-message").textContent = "Публикация сохранена.";
      await loadAdminPanel();
    } catch (error) {
      $("admin-message").textContent = error.message || "Не удалось сохранить публикацию.";
    } finally {
      button.disabled = false;
    }
  });
  $("admin-news-submissions").addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-moderate-news]");
    if (!button) return;
    const card = button.closest(".admin-report");
    button.disabled = true;
    $("admin-message").textContent = "";
    try {
      await saveAdminNewsAction({
        submission_id: Number(button.dataset.submissionId),
        status: button.dataset.moderateNews,
        moderator_comment: card.querySelector("textarea").value.trim(),
      });
      $("admin-message").textContent = "Решение по предложению сохранено.";
      await loadAdminPanel();
    } catch (error) {
      $("admin-message").textContent = error.message || "Не удалось обработать предложение.";
      button.disabled = false;
    }
  });
  $("admin-ambassador-create").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('button[type="submit"]');
    const reason = window.prompt("Укажите причину добавления партнёра.");
    if (!reason || !reason.trim()) {
      $("admin-message").textContent = "Для добавления партнёра нужна причина.";
      return;
    }
    button.disabled = true;
    $("admin-message").textContent = "";
    try {
      await savePartnerAdminAction({
        action: "assign_ambassador",
        user_id: Number(form.elements.user_id.value),
        active: true,
        reason: reason.trim(),
      });
      form.reset();
      $("admin-message").textContent = "Партнёр активирован.";
      await loadAdminPanel();
    } catch (error) {
      $("admin-message").textContent = error.message || "Не удалось добавить партнёра.";
    } finally {
      button.disabled = false;
    }
  });
  $("admin-ambassadors").addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-ambassador-user-id]");
    if (!button) return;
    const active = button.dataset.active === "true";
    if (
      !active
      && !window.confirm(
        "Отключить партнёра? Уже начатые оплаты сохранят условия промокода.",
      )
    ) return;
    const reason = window.prompt(
      active ? "Укажите причину активации партнёра." : "Укажите причину отключения партнёра.",
    );
    if (!reason || !reason.trim()) {
      $("admin-message").textContent = "Для изменения статуса нужна причина.";
      return;
    }
    button.disabled = true;
    $("admin-message").textContent = "";
    try {
      await savePartnerAdminAction({
        action: "assign_ambassador",
        user_id: Number(button.dataset.ambassadorUserId),
        active,
        reason: reason.trim(),
      });
      $("admin-message").textContent = active
        ? "Партнёр активирован."
        : "Партнёр отключён.";
      await loadAdminPanel();
    } catch (error) {
      $("admin-message").textContent = error.message || "Не удалось изменить партнёра.";
      button.disabled = false;
    }
  });
  const adminPromoForm = $("admin-promo-create");
  const adminPromoMessage = $("admin-promo-message");
  const promoValidationMessages = {
    ambassador_user_id: "Укажи Telegram ID активного партнёра из списка выше.",
    code: "Введи промокод длиной от 3 до 40 символов.",
    discount_percent: "Введи целое число от 0 до 100 для скидки.",
  };
  adminPromoForm.addEventListener("invalid", (event) => {
    adminPromoMessage.textContent = promoValidationMessages[event.target.name] || "Проверь поля формы.";
  }, true);
  adminPromoForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('button[type="submit"]');
    if (button.disabled) return;
    const partnerId = Number(form.elements.ambassador_user_id.value);
    const code = form.elements.code.value.trim();
    const length = Array.from(code.toUpperCase()).length;
    if (!Number.isSafeInteger(partnerId) || partnerId < 1) {
      adminPromoMessage.textContent = promoValidationMessages.ambassador_user_id;
      return;
    }
    if (length < 3 || length > 40) {
      adminPromoMessage.textContent = promoValidationMessages.code;
      return;
    }
    const discount = Number(form.elements.discount_percent.value);
    for (const field of form.elements) field.disabled = true;
    adminPromoMessage.textContent = "Создаём промокод…";
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 15000);
    try {
      const { promo } = await savePartnerAdminAction({
        action: "create_promo",
        ambassador_user_id: partnerId,
        code,
        discount_percent: discount,
      }, controller.signal);
      window.clearTimeout(timeout);
      form.reset();
      dirtyForms.delete(form);
      adminPromoMessage.textContent = `Промокод ${promo.code} создан.`;
      try {
        const overview = await (await api("/api/admin/partners")).json();
        renderPartnerManagement(overview);
      } catch {
        adminPromoMessage.textContent += " Не удалось обновить список. Нажми «Обновить» в админ-панели.";
      }
    } catch (error) {
      const unconfirmed = " Проверь список промокодов перед повтором.";
      if (error.name === "AbortError" || controller.signal.aborted) {
        adminPromoMessage.textContent = "Сервер не ответил вовремя." + unconfirmed;
      } else if (error instanceof TypeError) {
        adminPromoMessage.textContent = "Не удалось установить связь с MOVENTA." + unconfirmed;
      } else {
        adminPromoMessage.textContent = error.message || "Не удалось создать промокод.";
      }
    } finally {
      window.clearTimeout(timeout);
      for (const field of form.elements) field.disabled = false;
    }
  });
  $("admin-partner-promos").addEventListener("submit", async (event) => {
    const form = event.target.closest("form[data-promo-code]");
    if (!form) return;
    event.preventDefault();
    const active = form.elements.active.checked;
    if (
      !active
      && !window.confirm(
        "Отключить промокод? Начатые оплаты не изменятся.",
      )
    ) return;
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    $("admin-message").textContent = "";
    try {
      await savePartnerAdminAction({
        action: "update_promo",
        code: form.dataset.promoCode,
        discount_percent: Number(form.elements.discount_percent.value),
        active,
        reason: form.elements.reason.value,
      });
      $("admin-message").textContent = "Настройки промокода сохранены.";
      await loadAdminPanel();
    } catch (error) {
      $("admin-message").textContent = error.message || "Не удалось изменить промокод.";
      button.disabled = false;
    }
  });
  $("admin-partner-register-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    $("admin-message").textContent = "";
    try {
      const weekStart = form.elements.week_start.value;
      const response = await fetch(
        `/api/admin/partners/register?week_start=${encodeURIComponent(weekStart)}`,
        { headers },
      );
      if (!response.ok) {
        throw new Error((await response.text()) || "Не удалось загрузить реестр.");
      }
      renderPartnerRegister(await response.json());
    } catch (error) {
      $("admin-message").textContent = error.message || "Не удалось загрузить реестр.";
    } finally {
      button.disabled = false;
    }
  });
  $("admin-partner-register-export").addEventListener("click", () => {
    if (!currentPartnerRegister || !currentPartnerRegister.payouts.length) return;
    const quoteCsv = (value) => `"${String(value ?? "").replace(/"/g, '""')}"`;
    const rows = [
      [
        "week_start",
        "week_end",
        "payout_id",
        "paid_at_epoch",
        "ambassador_user_id",
        "amount_kopeks",
        "item_count",
        "payment_items",
      ],
      ...currentPartnerRegister.payouts.map((payout) => [
        currentPartnerRegister.week_start,
        currentPartnerRegister.week_end,
        payout.id,
        payout.paid_at,
        payout.ambassador_user_id,
        payout.amount_kopeks,
        payout.item_count,
        payout.items
          .map((item) => `${item.payment_ref}:${item.amount_kopeks}`)
          .join(";"),
      ]),
    ];
    const csv = `\uFEFF${rows.map((row) => row.map(quoteCsv).join(",")).join("\r\n")}`;
    const url = URL.createObjectURL(
      new Blob([csv], { type: "text/csv;charset=utf-8" }),
    );
    const link = document.createElement("a");
    link.href = url;
    link.download = `partner-register-${currentPartnerRegister.week_start}.csv`;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  $("admin-partner-rules").addEventListener("submit", async (event) => {
    const form = event.target.closest("form[data-rule-id]");
    if (!form) return;
    event.preventDefault();
    const button = form.querySelector("button[type=submit]");
    button.disabled = true;
    $("admin-message").textContent = "";
    const dateToTimestamp = (value) => value
      ? Math.floor(Date.parse(`${value}T00:00:00Z`) / 1000)
      : null;
    const value = (name) => form.elements[name].value;
    const checked = (name) => form.elements[name].checked;
    try {
      const response = await fetch("/api/admin/partners", {
        method: "POST",
        headers: { ...headers, "Content-Type": "application/json" },
        body: JSON.stringify({
          action: "save_reward_rule",
          rule_id: form.dataset.ruleId ? Number(form.dataset.ruleId) : null,
          ambassador_user_id: value("ambassador_user_id")
            ? Number(value("ambassador_user_id"))
            : null,
          city: value("city"),
          tariff: "subscription_30",
          discount_percent: Number(value("discount_percent")),
          reward_kopeks: Math.round(Number(value("reward_rubles")) * 100),
          first_payment_only: checked("first_payment_only"),
          renewal_reward: checked("renewal_reward"),
          valid_from: dateToTimestamp(value("valid_from")),
          valid_until: dateToTimestamp(value("valid_until")),
          active: checked("active"),
          reason: value("reason"),
        }),
      });
      if (!response.ok) {
        throw new Error((await response.text()) || "Не удалось сохранить правило.");
      }
      const result = await response.json();
      $("admin-message").textContent = form.dataset.ruleId
        ? `Правило №${result.reward_rule.id} обновлено.`
        : `Правило №${result.reward_rule.id} создано.`;
      await loadAdminPanel();
    } catch (error) {
      $("admin-message").textContent = error.message || "Не удалось сохранить правило.";
      button.disabled = false;
    }
  });
  $("admin-partner-review").addEventListener("click", async (event) => {
    const button = event.target.closest("[data-reprocess-accrual]");
    if (!button) return;
    if (!window.confirm(
      "Применить к этому платежу подходящее активное правило? Если правила нет, начисление останется в очереди.",
    )) return;
    button.disabled = true;
    $("admin-message").textContent = "";
    try {
      const response = await fetch("/api/admin/partners", {
        method: "POST",
        headers: { ...headers, "Content-Type": "application/json" },
        body: JSON.stringify({
          action: "reprocess_accrual",
          payment_ref: button.dataset.paymentRef,
        }),
      });
      if (!response.ok) {
        throw new Error((await response.text()) || "Не удалось проверить начисление.");
      }
      const result = await response.json();
      $("admin-message").textContent = result.applied
        ? "Правило применено; начисление доступно для выплаты."
        : "Подходящее правило не найдено; начисление осталось в очереди.";
      await loadAdminPanel();
    } catch (error) {
      $("admin-message").textContent = error.message || "Не удалось проверить начисление.";
      button.disabled = false;
    }
  });
  $("admin-partner-accruals").addEventListener("submit", async (event) => {
    const form = event.target.closest("form[data-payment-ref]");
    if (!form) return;
    event.preventDefault();
    const rewardRubles = Number(form.elements.reward_rubles.value);
    const rewardKopeks = Math.round(rewardRubles * 100);
    const oldReward = Number(form.dataset.oldReward);
    if (!window.confirm(
      `Изменить начисление с ${currency.format(oldReward / 100)} на ${currency.format(rewardKopeks / 100)}?`,
    )) return;
    const button = form.querySelector("button[type=submit]");
    button.disabled = true;
    $("admin-message").textContent = "";
    try {
      const response = await fetch("/api/admin/partners", {
        method: "POST",
        headers: { ...headers, "Content-Type": "application/json" },
        body: JSON.stringify({
          action: "correct_accrual",
          payment_ref: form.dataset.paymentRef,
          reward_kopeks: rewardKopeks,
          reason: form.elements.reason.value,
        }),
      });
      if (!response.ok) {
        throw new Error((await response.text()) || "Не удалось исправить начисление.");
      }
      const result = await response.json();
      $("admin-message").textContent = result.corrected
        ? "Начисление скорректировано; изменение записано в журнал."
        : "Сумма не изменилась.";
      await loadAdminPanel();
    } catch (error) {
      $("admin-message").textContent = error.message || "Не удалось исправить начисление.";
      button.disabled = false;
    }
  });
  $("admin-gamification-config").addEventListener("submit", async (event) => {
    const form = event.target.closest("form[data-gamification-form]");
    if (!form) return;
    event.preventDefault();
    const button = form.querySelector("button[type=submit]");
    button.disabled = true;
    $("admin-message").textContent = "";
    const payload = Object.fromEntries(new FormData(form).entries());
    form.querySelectorAll('input[type="number"]').forEach((input) => {
      payload[input.name] = Number(input.value);
    });
    form.querySelectorAll('input[type="checkbox"]').forEach((input) => {
      payload[input.name] = input.checked;
    });
    if (payload.level !== undefined) payload.level = Number(payload.level);
    if (payload.task_id !== undefined) payload.task_id = Number(payload.task_id);
    try {
      const response = await fetch("/api/admin/gamification", {
        method: "POST",
        headers: { ...headers, "Content-Type": "application/json" },
        body: JSON.stringify({
          action: form.dataset.gamificationForm,
          ...payload,
        }),
      });
      if (!response.ok) {
        throw new Error((await response.text()) || "Не удалось сохранить настройки.");
      }
      $("admin-message").textContent = "Настройки сохранены.";
      await loadAdminPanel();
    } catch (error) {
      $("admin-message").textContent = error.message || "Не удалось сохранить настройки.";
      button.disabled = false;
    }
  });
  $("admin-partner-payouts").addEventListener("click", async (event) => {
    const button = event.target.closest("[data-resolve-payout]");
    if (!button) return;
    const paid = button.dataset.status === "paid";
    const message = paid
      ? "Подтвердить, что выплата партнёру уже переведена вручную?"
      : "Отклонить запрос и вернуть сумму в доступный баланс партнёра?";
    if (!window.confirm(message)) return;
    button.disabled = true;
    $("admin-message").textContent = "";
    try {
      await api("/api/admin/partners", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          action: "resolve_payout",
          payout_id: Number(button.dataset.payoutId),
          status: button.dataset.status,
        }),
      });
      $("admin-message").textContent = paid
        ? "Выплата отмечена как оплаченная."
        : "Запрос отклонён; баланс партнёра восстановлен.";
      await loadAdminPanel();
    } catch (error) {
      $("admin-message").textContent = error.message || "Не удалось обработать выплату.";
      button.disabled = false;
    }
  });
  $("admin-reports").addEventListener("click", async (event) => {
    const button = event.target.closest("[data-moderate-report]");
    if (!button) return;
    button.disabled = true;
    $("admin-message").textContent = "";
    try {
      const response = await fetch(`/api/admin/reports/${button.dataset.reportId}`, {
        method: "PATCH",
        headers: { ...headers, "Content-Type": "application/json" },
        body: JSON.stringify({ status: button.dataset.status }),
      });

      $("export-data").addEventListener("click", async (event) => {
        const button = event.currentTarget;
        button.disabled = true;
        $("privacy-message").textContent = "";
        try {
          const response = await api("/api/privacy/export");
          const downloadUrl = URL.createObjectURL(await response.blob());
          const link = document.createElement("a");
          link.href = downloadUrl;
          link.download = "moventa-data-export.json";
          link.click();
          window.setTimeout(() => URL.revokeObjectURL(downloadUrl), 1000);
          $("privacy-message").textContent = "Копия данных подготовлена.";
        } catch (error) {
          $("privacy-message").textContent = error.message || "Не удалось скачать данные.";
          showError(error);
        } finally {
          button.disabled = false;
        }
      });

      $("delete-data").addEventListener("click", async (event) => {
        if (!window.confirm(
          "Удалить профиль и все данные Moventa? Это действие нельзя отменить.",
        )) return;
        const button = event.currentTarget;
        button.disabled = true;
        $("privacy-message").textContent = "";
        try {
          await api("/api/privacy/delete", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ confirm: true }),
          });
          document.querySelectorAll(".onboarding-screen, .subscription-screen")
            .forEach((screen) => { screen.hidden = true; });
          ++rewardsRequest;
          ++journeyRequest;
          rewardsState = journeyState = null;
          const shell = document.querySelector(".app-shell");
          shell.replaceChildren();
          const message = document.createElement("section");
          message.className = "privacy-card";
          const title = document.createElement("h1");
          title.textContent = "Данные удалены";
          const detail = document.createElement("p");
          detail.textContent = "Данные приложения удалены. При повторном запуске можно будет создать новый профиль.";
          message.append(title, detail);
          shell.appendChild(message);
        } catch (error) {
          $("privacy-message").textContent = error.message || "Не удалось удалить данные.";
          showError(error);
          button.disabled = false;
        }
      });
      if (!response.ok) throw new Error("Не удалось изменить статус сообщения.");
      await loadAdminPanel();
    } catch (error) {
      $("admin-message").textContent = error.message || "Не удалось выполнить модерацию.";
      button.disabled = false;
    }
  });

  $("report-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector("button[type=submit]");
    button.disabled = true;
    $("report-message").textContent = "";
    try {
      await api("/api/reports", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          work_type: workType,
          category: form.elements.category.value,
          district: form.elements.district.value,
          details: form.elements.details.value.trim(),
        }),
      });
      form.elements.details.value = "";
      dirtyForms.delete(form);
      $("report-message").textContent = "Спасибо! Сообщение появится на карте.";
      if (tg && tg.HapticFeedback) tg.HapticFeedback.notificationOccurred("success");
      await Promise.all([loadDriverReports(), refreshMarketStats()]);
    } catch (error) {
      $("report-message").textContent = error.message || "Не удалось отправить сообщение.";
      showError(error);
    } finally {
      button.disabled = false;
    }
  });

  $("profile-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = $("save-profile");
    button.disabled = true;
    $("profile-message").textContent = "";
    const value = (name) => form.elements[name].value;
    const year = value("vehicle_year");
    const payload = {
      work_type: value("work_type"),
      vehicle_type: value("vehicle_type"),
      base_bonus_level: value("base_bonus_level"),
      vehicle_make: value("vehicle_make"),
      vehicle_model: value("vehicle_model"),
      city: value("city"),
      vehicle_year: year ? Number(year) : null,
      fuel_type: value("fuel_type"),
      weekly_income_goal: Number(value("weekly_income_goal") || 0),
      reminders_enabled: form.elements.reminders_enabled.checked,
      medical_book_expiry: value("medical_book_expiry"),
      license_expiry: value("license_expiry"),
      osago_expiry: value("osago_expiry"),
      inspection_expiry: value("inspection_expiry"),
      taxi_permit_expiry: value("taxi_permit_expiry"),
    };
    try {
      await api("/api/profile", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      dirtyForms.delete(form);
      $("profile-message").textContent = "Профиль сохранён.";
      $("document-message").textContent = "Документы сохранены.";
      if (tg && tg.HapticFeedback) tg.HapticFeedback.notificationOccurred("success");
      await loadProfile(workType);
      await loadDashboard();
    } catch (error) {
      showError(error);
    } finally {
      button.disabled = false;
    }
  });

  $("notification-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector("button[type=submit]");
    button.disabled = true;
    $("notification-message").textContent = "";
    const fields = [
      "demand_changes", "promising_areas", "weather_changes", "city_events",
      "traffic_events", "personal_recommendations", "financial_reminders",
    ];
    const payload = Object.fromEntries(
      fields.map((field) => [field, form.elements[field].checked]),
    );
    payload.watched_districts = Array.from(
      form.elements.watched_districts.selectedOptions,
      (option) => option.value,
    );
    payload.work_start = form.elements.work_start.value;
    payload.work_end = form.elements.work_end.value;
    try {
      await api("/api/notifications/preferences", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      watchedDistricts = payload.watched_districts;
      dirtyForms.delete(form);
      $("notification-message").textContent = "Настройки сохранены.";
    } catch (error) {
      $("notification-message").textContent = error.message || "Не удалось сохранить настройки.";
      showError(error);
    } finally {
      button.disabled = false;
    }
  });

  let onboardingDocumentVersions = null;
  function setOnboardingDocuments(documents) {
    onboardingDocumentVersions = documents;
    $("onboarding-documents").hidden = !documents;
    $("onboarding-acceptance").required = Boolean(documents);
    $("onboarding-acceptance").checked = false;
    $("onboarding-policy").required = Boolean(documents);
    $("onboarding-policy").checked = false;
  }

  $("onboarding-form").addEventListener("change", (event) => {
    if (event.target.name !== "work_type") return;
    const taxi = event.target.value === "taxi";
    const vehicle = $("onboarding-vehicle");
    for (const option of vehicle.options) {
      option.hidden = option.disabled = taxi && !["", "car", "other"].includes(option.value);
    }
    if (vehicle.selectedOptions[0]?.disabled) vehicle.value = "";
    $("onboarding-intro").textContent = taxi
      ? "Запиши поездку и расходы, чтобы увидеть, сколько осталось. Можно начать без фото."
      : "Запиши доставку вручную или выбери район для плана смены. Фото не обязательно.";
  });

  $("onboarding-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = $("complete-onboarding");
    const message = $("onboarding-message");
    button.disabled = true;
    message.textContent = "";
    try {
      const acceptance = onboardingDocumentVersions ? {
        ...onboardingDocumentVersions, accepted: $("onboarding-acceptance").checked,
        policy_acknowledged: $("onboarding-policy").checked,
      } : null;
      const response = await api("/api/onboarding", {
        method: "POST",
        returnConflict: true,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: $("onboarding-name").value.trim(),
          work_type: form.elements.work_type.value,
          vehicle_type: $("onboarding-vehicle").value,
          acceptance,
        }),
      });
      if (response.status === 409) {
        setOnboardingDocuments((await response.json()).documents);
        message.textContent = "Ознакомься с актуальными документами и подтверди соглашение.";
        return;
      }
      const profile = await loadProfile();
      if (!profile.onboarding_complete) {
        throw new Error("Не удалось сохранить профиль. Попробуй ещё раз.");
      }
      if (!profile.subscription || !profile.subscription.active) {
        $("onboarding-screen").hidden = true;
        showSubscriptionScreen(profile.subscription);
        return;
      }
      $("onboarding-screen").hidden = true;
      loadHomePanels();
      if (tg && tg.HapticFeedback) tg.HapticFeedback.notificationOccurred("success");
      loadCityWeather().catch(showError);
      loadMapResources().catch(showError);
    } catch (error) {
      message.textContent = error.message || "Не удалось сохранить профиль. Попробуй ещё раз.";
      showError(error);
    } finally {
      button.disabled = false;
    }
  });

  $("coefficient-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = event.currentTarget.querySelector("button[type=submit]");
    button.disabled = true;
    $("coefficient-message").textContent = "";
    try {
      await api("/api/coefficients", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          district: $("coefficient-district").value,
          work_type: workType,
          ...(workType === "courier"
            ? { increase_percent: Number($("coefficient").value) }
            : { coefficient: Number($("coefficient").value) }),
          weather: $("weather").value,
        }),
      });
      $("coefficient").value = "";
      $("coefficient-message").textContent = workType === "courier"
        ? "Спасибо! Повышение коэффициента добавлено."
        : "Спасибо! Коэффициент добавлен.";
      if (tg && tg.HapticFeedback) tg.HapticFeedback.notificationOccurred("success");
      await loadDashboard();
    } catch (error) {
      showError(error);
    } finally {
      button.disabled = false;
    }
  });

  $("shift-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = $("save-shift");
    button.disabled = true;
    $("shift-message").textContent = "";
    const form = event.currentTarget;
    const wasEditing = editingShiftId !== null;
    const shiftId = editingShiftId;
    const completionId = completingActiveShiftId;
    const value = (name) => Number(form.elements[name].value || 0);
    try {
      const payload = {
        work_type: workType,
        district: $("shift-district").value || null,
        work_date: form.elements.work_date.value,
        gross_income: value("gross_income"),
        tips: value("tips"),
        fuel_cost: value("fuel_cost"),
        commission_cost: value("commission_cost"),
        maintenance_cost: value("maintenance_cost"),
        other_cost: value("other_cost"),
        rental_cost: value("rental_cost"),
        insurance_cost: value("insurance_cost"),
        tax_cost: value("tax_cost"),
        depreciation_cost: value("depreciation_cost"),
        charging_cost: value("charging_cost"),
        connectivity_cost: value("connectivity_cost"),
        hours_worked: value("hours_worked"),
        started_at: form.elements.started_at.value || null,
        distance_km: value("distance_km"),
        orders_count: Number(form.elements.orders_count.value || 0),
        orders_count_known: form.elements.orders_count.value !== "",
        cash_expenses_known: $("shift-expenses-known").checked,
      };
      if (wasEditing) {
        const editPayload = {
          ...payload,
          reason: form.elements.edit_reason.value.trim(),
        };
        delete editPayload.work_type;
        await api(`/api/shifts/${shiftId}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(editPayload),
        });
      } else if (completionId !== null) {
        await api(`/api/shifts/${completionId}/complete`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        completingActiveShiftId = null;
        if (activeShift?.id === completionId) activeShift = null;
        syncActiveShiftTimer();
        syncShiftHoursInput();
      } else {
        manualShiftRequestKey ||= window.crypto.randomUUID();
        payload.request_key = manualShiftRequestKey;
        await api("/api/shifts", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
      }
      manualShiftRequestKey = null;
      const selectedDistrict = $("shift-district").value;
      form.reset();
      setWorkDate();
      if (wasEditing) resetShiftEditMode();
      $("shift-district").value = selectedDistrict;
      updateShiftPreview();
      $("shift-message").textContent = wasEditing
        ? "Изменения смены сохранены."
        : "Смена сохранена. Хорошая работа!";
      if (tg && tg.HapticFeedback) tg.HapticFeedback.notificationOccurred("success");
      dirtyForms.delete(form);
      if (!wasEditing) setView("overview");
      Promise.allSettled([loadDashboard(), loadActiveShift(), loadOverviewInsights()]);
    } catch (error) {
      showError(error);
    } finally {
      button.disabled = false;
    }
  });

  $("onboarding-retry").addEventListener("click", () => window.location.reload());
  setWorkDate();
  renderMyShift();
  const paymentReturn =
    new URLSearchParams(window.location.search).get("payment") === "return";
  if (hasTelegramAuth) {
    const onboardingScreen = $("onboarding-screen");
    const onboardingForm = $("onboarding-form");
    onboardingScreen.hidden = false;
    onboardingForm.hidden = true;
    $("onboarding-message").textContent = "Проверяем профиль…";
    (async () => {
      try {
        const profile = await loadProfile();
        if (!profile.onboarding_complete) {
          const { documents, required } = await (await api("/api/onboarding/documents")).json();
          if (required && !documents) {
            $("onboarding-retry").hidden = false;
            $("onboarding-message").textContent = "Регистрация временно недоступна. Документы ещё не готовы.";
            return;
          }
          setOnboardingDocuments(documents);
          onboardingForm.hidden = false;
          $("onboarding-title").textContent = "Расскажи о себе";
          $("onboarding-intro").textContent = "Заполни профиль один раз, чтобы открыть MOVENTA.";
          $("onboarding-message").textContent = "";
          $("onboarding-name").focus();
          return;
        }
        if (
          paymentReturn
          && profile.subscription
          && profile.subscription.status !== "paid"
        ) {
          onboardingScreen.hidden = true;
          showSubscriptionScreen(profile.subscription);
          paymentInProgress = true;
          refreshAfterPayment().catch(showError);
          return;
        }
        if (!profile.subscription || !profile.subscription.active) {
          onboardingScreen.hidden = true;
          showSubscriptionScreen(profile.subscription);
          return;
        }
        onboardingScreen.hidden = true;
        loadHomePanels();
        loadCityWeather().catch(showError);
        loadMapResources().catch(showError);
      } catch (error) {
        if (error.status === 402) {
          onboardingScreen.hidden = true;
          return;
        }
        $("onboarding-message").textContent = error.message || "Не удалось проверить профиль.";
        $("onboarding-retry").hidden = false;
        showError(error);
      }
    })();
  } else {
    const notice = '<p class="empty-note">Telegram не передал данные авторизации. Отправь боту /start и открой Mini App кнопкой под новым сообщением.</p>';
    $("recommendations").innerHTML = notice;
    $("district-groups").innerHTML = notice;
    $("week-chart").innerHTML = notice;
    $("expense-breakdown").innerHTML = notice;
    $("recent-shifts").innerHTML = notice;
    $("shift-history").innerHTML = notice;
    $("finance-chart").innerHTML = notice;
    loadOverviewInsights();
    loadRewards();
    loadJourney();
    loadScreenshotOrders();
  }
  const refreshVisibleMarketStats = () => {
    if (hasTelegramAuth && !document.hidden) {
      const refreshes = [];
      if (hasPlanFeature("map")) refreshes.push(refreshMarketStats());
      if (hasPlanFeature("observations")) refreshes.push(loadDriverReports());
      if (refreshes.length) Promise.all(refreshes).catch(showError);
    }
  };
  window.setInterval(refreshVisibleMarketStats, 60_000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      refreshVisibleMarketStats();
      if (document.querySelector("#view-districts").classList.contains("active")) {
        window.setTimeout(() => {
          renderCoefficientMap(districtGroups, true);
          fitCoefficientMapToViewport();
        }, 250);
      }
    }
  });
  $("refresh-location")?.addEventListener("click", detectCurrentDistrict);
  document.querySelectorAll("[data-finance-tab]").forEach((button) => {
    button.addEventListener("click", () => {
      reviewOrders = false;
      financeTab = button.dataset.financeTab;
      renderFinanceTab();
      if (financeTab === "orders") loadScreenshotOrders();
    });
  });
  document.querySelectorAll("[data-map-layer]").forEach((button) => {
    button.addEventListener("click", () => {
      document.querySelectorAll("[data-map-layer]").forEach((item) => item.classList.remove("active"));
      button.classList.add("active");
      const layer = button.dataset.mapLayer;
      const select = $("map-layer");
      if (select) {
        select.value = layer;
        select.dispatchEvent(new Event("change"));
      }
    });
  });
  $("reference-location-button")?.addEventListener("click", () => {
    detectCurrentDistrict();

  });
})();
