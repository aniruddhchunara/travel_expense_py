(function () {
    function readCookie(name) {
        const m = document.cookie.match(new RegExp("(?:^|; )" + name + "=([^;]*)"));
        return m ? decodeURIComponent(m[1]) : null;
    }

    function normalize(value) {
        return value === "light" ? "light" : "dark";
    }

    const fromCookie = readCookie("rl_theme");
    let fromStorage = null;
    try {
        fromStorage = window.localStorage.getItem("rl_theme");
    } catch (_) {
        fromStorage = null;
    }
    const theme = normalize(fromCookie || fromStorage || document.documentElement.getAttribute("data-theme") || "dark");
    document.documentElement.setAttribute("data-theme", theme);
    try {
        window.localStorage.setItem("rl_theme", theme);
    } catch (_) {}

    window.applyRoamTheme = function (next) {
        const resolved = normalize(next);
        document.documentElement.setAttribute("data-theme", resolved);
        document.cookie = "rl_theme=" + resolved + "; path=/; max-age=" + (365 * 24 * 60 * 60) + "; samesite=lax";
        try {
            window.localStorage.setItem("rl_theme", resolved);
        } catch (_) {}
        return resolved;
    };
})();
