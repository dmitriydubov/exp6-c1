package gauntlet.risk.probe;

import gauntlet.risk.probe.Endpoints.Endpoint;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Collection;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;
import org.springframework.web.context.WebApplicationContext;

/**
 * riskProbes (gauntlet/risks.md, "Пробы"): the boundary input probe of the endpoints in the scope of the risk map and
 * the error handler probe, inside the project's own Spring Boot test context. The test the kit generates into the
 * application's package (gauntlet/gradle/risks.gradle) calls {@link #run}; the risk map (gauntlet/tools/risk_map.py,
 * its "probe" part) gives the scope, the budget and the owner's exclusions. MockMvc is built on the context alone,
 * without the servlet filters: a probe goes to the controller, not to the login.
 */
public final class RiskProbes {
    static final String MAP = "gauntlet.risk.map";
    static final String REPORT = "gauntlet.risk.probe.report";
    static final String RUN = "gauntlet.risk.run";

    private RiskProbes() {
    }

    public static void run(WebApplicationContext context, String fixturesClass) throws Exception {
        Map<?, ?> map = (Map<?, ?>) Json.parse(Files.readString(Path.of(property(MAP)), StandardCharsets.UTF_8));
        Map<?, ?> probe = (Map<?, ?>) map.get("probe");
        String where = String.valueOf(map.get("where"));
        long budget = Long.parseLong(String.valueOf(probe.get("budgetMs")));
        int digits = Integer.parseInt(String.valueOf(probe.get("digits")));
        Set<String> scope = new HashSet<>();
        ((Collection<?>) probe.get("scope")).forEach(item -> scope.add(String.valueOf(item)));
        Report report = new Report();
        if (probe.get("baselineFile") != null && probe.get("baseline") instanceof Collection<?> entries) {
            report.baseline(String.valueOf(probe.get("baselineFile")), String.valueOf(probe.get("baselineCommand")),
                    entries);
        }
        Fixtures fixtures = Fixtures.of(context, fixturesClass);
        List<Endpoint> endpoints = new ArrayList<>();
        Set<String> controllersInScope = new HashSet<>();
        Set<String> probedControllers = new HashSet<>();
        for (Endpoint endpoint : Endpoints.all(context)) {
            if (!Endpoints.inScope(endpoint, scope)) {
                continue;
            }
            String controller = endpoint.handler().getBeanType().getName();
            controllersInScope.add(controller);
            String reason = Endpoints.excluded(endpoint, (Collection<?>) probe.get("exclude"));
            if (reason != null) {
                report.excluded(endpoint, reason);
            } else {
                endpoints.add(endpoint);
                probedControllers.add(controller);
            }
        }
        for (String controller : controllersInScope) {
            if (!probedControllers.contains(controller)) {
                report.handlerExcluded(controller);
            }
        }
        MockMvc mvc = MockMvcBuilders.webAppContextSetup(context).build();
        Prober prober = new Prober(mvc, context, fixtures, new Prober.Limits(budget, digits), report);
        for (Endpoint endpoint : endpoints) {
            prober.probe(endpoint);
        }
        if (!endpoints.isEmpty()) {
            HandlerProbe.probe(context, endpoints, report);
        }
        report.write(Path.of(property(REPORT)), where, budget, fixtures.present());
        if ("all".equals(map.get("scope"))) {
            // the id of the Gradle run (risks.gradle): risk_map.py --baseline takes this report only with the debt of
            // riskCensus of the same run
            String run = System.getProperty(RUN, "");
            report.writeDebt(Path.of(property(REPORT)), "# riskProbes scope=all head=" + map.get("head")
                    + (run.isBlank() ? "" : " run=" + run) + " module=" + map.get("module"));
        }
        if (report.failed()) {
            throw new AssertionError(report.headline(where) + " - " + Path.of(property(REPORT)).resolve("probes.txt"));
        }
    }

    private static String property(String name) {
        String value = System.getProperty(name);
        if (value == null || value.isBlank()) {
            throw new IllegalStateException("no system property " + name + ": riskProbes of the kit sets it");
        }
        return value;
    }
}
