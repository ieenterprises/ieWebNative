/**
 * ieWebNative Theme Controller (Light Mode Only)
 * Enforces crisp Day / Light mode across the entire application.
 */

(function (window) {
    'use strict';

    const STORAGE_KEY = 'iewebnative_theme';

    function enforceLightTheme() {
        try {
            localStorage.removeItem(STORAGE_KEY);
        } catch (e) {}
        document.documentElement.setAttribute('data-theme', 'light');
        document.documentElement.setAttribute('data-theme-pref', 'light');
    }

    enforceLightTheme();

    document.addEventListener('DOMContentLoaded', enforceLightTheme);

    window.ThemeService = {
        getPreference: function() { return 'light'; },
        getEffectiveTheme: function() { return 'light'; },
        setTheme: function() { enforceLightTheme(); },
        toggle: function() { enforceLightTheme(); }
    };

})(window);
