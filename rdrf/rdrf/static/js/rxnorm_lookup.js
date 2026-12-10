(function ($) {
    "use strict";

    $(document).on("focusin", "[data-rdrf-rxnorm] input[data-rdrf-rxnorm-cde]", function () {
        var input = $(this);
        if (input.prop("readonly") || input.prop("disabled")) {
            return;
        }
        if (input.data("rdrfRxnormReady")) {
            if (input.val()) {
                input.autocomplete("search", input.val());
            }
            return;
        }
        input.data("rdrfRxnormReady", true);
        var container = input.closest("[data-rdrf-rxnorm]");
        var token = container.find("input[type=hidden]");
        var status = container.find("[data-rdrf-rxnorm-status]");
        var form = input.closest("form");
        var requestNumber = 0;

        input.on("input", function () {
            requestNumber++;
            token.val("");
            status.removeClass("visually-hidden").text("");
        });
        input.autocomplete({
            minLength: 1,
            delay: 250,
            appendTo: container.find("[data-rdrf-rxnorm-results]"),
            source: function (request, respond) {
                var requestId = ++requestNumber;
                $.ajax({
                    url: form.data("rdrf-rxnorm-url"),
                    method: "POST",
                    data: {
                        csrfmiddlewaretoken: form.find("[name=csrfmiddlewaretoken]").val(),
                        section: input.attr("data-rdrf-rxnorm-section"),
                        cde: input.attr("data-rdrf-rxnorm-cde"),
                        q: request.term.length < 2 ? "" : request.term
                    }
                }).done(function (data) {
                    if (requestId !== requestNumber) {
                        respond([]);
                        return;
                    }
                    status.removeClass("visually-hidden").text(request.term.length < 2
                        ? gettext("Type at least 2 characters to search, or use the name you entered.")
                        : data.results.length ? "" : gettext("No matches found. You can use the name you entered."));
                    var results = data.results.map(function (item) {
                        var label = item.name;
                        if (item.name.toLowerCase().indexOf(request.term.toLowerCase()) === -1 &&
                            item.matched_name.toLowerCase() !== item.name.toLowerCase()) {
                            label += " \u2014 " + item.matched_name;
                        }
                        if (item.tty === "BN") {
                            label += " \u2014 " + gettext("brand name");
                        }
                        return {
                            label: label,
                            value: item.name,
                            token: item.token
                        };
                    });
                    results.unshift({
                        label: gettext("Use the name I entered:") + " " + request.term,
                        value: request.term,
                        token: "free"
                    });
                    respond(results);
                }).fail(function () {
                    if (requestId === requestNumber) {
                        status.removeClass("visually-hidden").text(gettext("Medication search is temporarily unavailable. This field cannot be changed."));
                    }
                    respond([]);
                });
            },
            focus: function () {
                return false;
            },
            select: function (event, item) {
                requestNumber++;
                input.val(item.item.value);
                token.val(item.item.token);
                status.addClass("visually-hidden").text(item.item.token === "free"
                    ? gettext("Name entered. Save the form to keep it.")
                    : gettext("Medicine selected. Save the form to keep it."));
                input.trigger("change");
                return false;
            }
        });
        if (input.val()) {
            input.autocomplete("search", input.val());
        }
    });
}(jQuery));
