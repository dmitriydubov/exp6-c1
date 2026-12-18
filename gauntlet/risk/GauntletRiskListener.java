package gauntlet.risk;

import java.io.BufferedWriter;
import java.io.IOException;
import java.io.OutputStream;
import java.io.UncheckedIOException;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import java.util.TreeMap;
import java.util.TreeSet;
import org.junit.platform.engine.TestExecutionResult;
import org.junit.platform.engine.TestSource;
import org.junit.platform.engine.TestTag;
import org.junit.platform.engine.support.descriptor.ClassSource;
import org.junit.platform.engine.support.descriptor.ClasspathResourceSource;
import org.junit.platform.engine.support.descriptor.FilePosition;
import org.junit.platform.engine.support.descriptor.FileSource;
import org.junit.platform.engine.support.descriptor.MethodSource;
import org.junit.platform.launcher.TestExecutionListener;
import org.junit.platform.launcher.TestIdentifier;
import org.junit.platform.launcher.TestPlan;

/**
 * Records every test that riskTest and riskAcceptanceTest run: its outcome, its risk-* tags (its own and those of
 * its containers - a tagged class tags its methods, a tagged feature its scenarios) and where it comes from, and the
 * lines each risk class's passing tests executed. riskCoverage and riskCensus (gauntlet/tools/risk_map.py --census)
 * read what it writes.
 *
 * <p>The kit puts it on the classpath of those two tasks only; the JUnit Platform launcher finds it through
 * ServiceLoader (META-INF/services/org.junit.platform.launcher.TestExecutionListener). Without the system property
 * gauntlet.risk.results - the directory of the records - it records nothing. Each test JVM writes a file of its own,
 * one line per test: status, tags (comma-separated), source, display name, separated by tabs. The source of a test
 * method is class#method, of a scenario its feature file from the project directory with the line.
 *
 * <p>The coverage (5.2.2): a line counts for a risk class only when a passing test tagged with that class executed it.
 * The JaCoCo agent of the test JVM (org.jacoco.agent.rt.RT, on the system class loader with the agent) is dumped and
 * reset whenever a test or a container starts or finishes, so each dump holds what ran between two events. That
 * window belongs to the nodes that ran in it: the running tests, or the innermost running container between them (a
 * class's @BeforeAll and @AfterAll, its static initialisation and the test instance, which JUnit Jupiter creates
 * before it reports the test started). A window counts only when all its nodes are tests (5.2.2, contract 14.1: a
 * container's own work is no test's), once all of them finished, for the risk classes all of them carry and only if
 * all of them were successful: tests that run in parallel in one JVM share a window, and its lines count only for the
 * classes they share. @BeforeEach and @AfterEach run inside their test. The execution data of a class goes to
 * coverage/&lt;class&gt;/*.exec; notes-*.txt says how many windows lost a class that way ("shared N") or that the agent
 * was missing ("no-agent &lt;why&gt;").
 *
 * <p>5.2.2 (contract 16.1): the kit runs these tests one at a time, and notes-*.txt names each parallel switch in
 * effect in the test JVM all the same ("parallel &lt;key&gt;") - the configuration parameters of the test plan, which
 * the engines read: a -D of _JAVA_OPTIONS or of the project's doFirst outranks the kit's. riskCensus fails with it.
 */
public final class GauntletRiskListener implements TestExecutionListener {
    static final String RESULTS = "gauntlet.risk.results";
    static final String COVERAGE = "coverage";
    private static final String TAG_PREFIX = "risk-";
    private static final String AGENT = "org.jacoco.agent.rt.RT";
    private static final String[] PARALLEL = {"junit.jupiter.execution.parallel.enabled",
            "cucumber.execution.parallel.enabled"};

    private TestPlan plan;
    private BufferedWriter out;
    private Path coverage;
    private Object agent;
    private Method dump;
    private String noAgent;
    private final Map<String, TestIdentifier> running = new LinkedHashMap<>();
    private final Map<String, Boolean> successful = new HashMap<>();
    private final List<Window> pending = new ArrayList<>();
    private final Map<String, OutputStream> data = new TreeMap<>();
    private final List<String> parallel = new ArrayList<>();
    private int shared;

    /** What the agent recorded between two events, and the nodes that ran in that time. */
    private static final class Window {
        final byte[] executionData;
        final List<TestIdentifier> nodes;

        Window(byte[] executionData, List<TestIdentifier> nodes) {
            this.executionData = executionData;
            this.nodes = nodes;
        }
    }

    @Override
    public synchronized void testPlanExecutionStarted(TestPlan testPlan) {
        String dir = System.getProperty(RESULTS);
        if (dir == null || dir.isBlank()) {
            return;
        }
        plan = testPlan;
        for (String key : PARALLEL) {
            if (testPlan.getConfigurationParameters().getBoolean(key).orElse(false)) {
                parallel.add(key);
            }
        }
        try {
            Path folder = Paths.get(dir);
            Files.createDirectories(folder);
            out = Files.newBufferedWriter(Files.createTempFile(folder, "tests-", ".tsv"), StandardCharsets.UTF_8);
            out.flush();
            coverage = Files.createDirectories(folder.resolve(COVERAGE));
        } catch (IOException e) {
            throw new UncheckedIOException("gauntlet: cannot write the records of the risk-* tests into " + dir, e);
        }
        findAgent();
        // what ran before the first test - discovery, class initialisation - belongs to no test
        dump();
    }

    @Override
    public synchronized void executionStarted(TestIdentifier node) {
        if (out == null) {
            return;
        }
        window();
        running.put(node.getUniqueId(), node);
    }

    @Override
    public synchronized void executionSkipped(TestIdentifier test, String reason) {
        if (test.isTest()) {
            record("SKIPPED", test);
        }
    }

    @Override
    public synchronized void executionFinished(TestIdentifier node, TestExecutionResult result) {
        if (out == null) {
            return;
        }
        window();
        running.remove(node.getUniqueId());
        successful.put(node.getUniqueId(), result.getStatus() == TestExecutionResult.Status.SUCCESSFUL);
        if (node.isTest()) {
            record(result.getStatus().name(), node);
        }
        settle();
    }

    @Override
    public synchronized void testPlanExecutionFinished(TestPlan testPlan) {
        if (out == null) {
            return;
        }
        try {
            window();
            settle();
            notes();
            for (OutputStream stream : data.values()) {
                stream.close();
            }
            out.close();
        } catch (IOException e) {
            throw new UncheckedIOException("gauntlet: cannot finish the records of the risk-* tests", e);
        } finally {
            data.clear();
            parallel.clear();
            pending.clear();
            running.clear();
            successful.clear();
            out = null;
            plan = null;
        }
    }

    private void findAgent() {
        try {
            Class<?> rt = Class.forName(AGENT, true, ClassLoader.getSystemClassLoader());
            agent = rt.getMethod("getAgent").invoke(null);
            dump = Class.forName("org.jacoco.agent.rt.IAgent", true, ClassLoader.getSystemClassLoader())
                    .getMethod("getExecutionData", boolean.class);
        } catch (InvocationTargetException e) {
            noAgent = String.valueOf(e.getCause());
        } catch (ReflectiveOperationException | LinkageError e) {
            noAgent = e.toString();
        }
    }

    /** The execution data since the last dump, and the agent reset; null without the agent. */
    private byte[] dump() {
        if (dump == null) {
            return null;
        }
        try {
            return (byte[]) dump.invoke(agent, true);
        } catch (ReflectiveOperationException e) {
            throw new IllegalStateException("gauntlet: cannot read the JaCoCo agent of the risk-* tests", e);
        }
    }

    /**
     * The window that ends now: what the agent recorded since the last event, and the nodes that ran in it. A window
     * with a container among them - alone, or next to a test of another class - counts for no class, and is dropped.
     */
    private void window() {
        byte[] executed = dump();
        if (executed == null || running.isEmpty() || !hasClasses(executed)) {
            return;
        }
        List<TestIdentifier> nodes = new ArrayList<>();
        for (TestIdentifier node : running.values()) {
            if (running.values().stream().noneMatch(other -> other != node && isAncestor(node, other))) {
                nodes.add(node);
            }
        }
        if (nodes.stream().allMatch(TestIdentifier::isTest)) {
            pending.add(new Window(executed, nodes));
        }
    }

    /** Whether node is a container of other (one of its parents). */
    private boolean isAncestor(TestIdentifier node, TestIdentifier other) {
        for (Optional<TestIdentifier> at = plan.getParent(other); at.isPresent(); at = plan.getParent(at.get())) {
            if (at.get().getUniqueId().equals(node.getUniqueId())) {
                return true;
            }
        }
        return false;
    }

    /**
     * Whether a dump holds the data of a class: JaCoCo's exec format starts with a header block (5 bytes) and a session
     * block (type, id as modified UTF-8 with its length, start and dump time); class blocks follow only for classes
     * with an executed probe. A dump this reading does not recognise counts as one with classes.
     */
    private static boolean hasClasses(byte[] executed) {
        if (executed.length < 8 || executed[0] != 0x01 || executed[5] != 0x10) {
            return true;
        }
        int session = 5 + 1 + 2 + (((executed[6] & 0xff) << 8) | (executed[7] & 0xff)) + 8 + 8;
        return executed.length > session;
    }

    /** The windows whose nodes all finished: to the classes all of them carry, when all of them were successful. */
    private void settle() {
        for (Iterator<Window> it = pending.iterator(); it.hasNext(); ) {
            Window window = it.next();
            if (!window.nodes.stream().allMatch(node -> successful.containsKey(node.getUniqueId()))) {
                continue;
            }
            it.remove();
            if (!window.nodes.stream().allMatch(node -> successful.get(node.getUniqueId()))) {
                continue;
            }
            Set<String> classes = null;
            Set<String> any = new TreeSet<>();
            for (TestIdentifier node : window.nodes) {
                Set<String> tags = tags(node);
                any.addAll(tags);
                if (classes == null) {
                    classes = tags;
                } else {
                    classes.retainAll(tags);
                }
            }
            if (classes == null) {
                continue;
            }
            if (!any.equals(classes)) {
                shared++;
            }
            for (String cls : classes) {
                write(cls, window.executionData);
            }
        }
    }

    private void write(String cls, byte[] executed) {
        try {
            OutputStream stream = data.get(cls);
            if (stream == null) {
                Path folder = Files.createDirectories(coverage.resolve(cls));
                stream = Files.newOutputStream(Files.createTempFile(folder, "tests-", ".exec"));
                data.put(cls, stream);
            }
            // a dump is a whole exec file with its header: JaCoCo reads dumps written one after another
            stream.write(executed);
            stream.flush();
        } catch (IOException e) {
            throw new UncheckedIOException("gauntlet: cannot write the coverage of the risk-* tests", e);
        }
    }

    private void notes() throws IOException {
        List<String> lines = new ArrayList<>();
        if (noAgent != null) {
            lines.add("no-agent " + flat(noAgent));
        }
        if (shared > 0) {
            lines.add("shared " + shared);
        }
        for (String key : parallel) {
            lines.add("parallel " + key);
        }
        if (!lines.isEmpty()) {
            Files.write(Files.createTempFile(coverage, "notes-", ".txt"), lines, StandardCharsets.UTF_8);
        }
    }

    /** The risk-* tags of a node: its own and those of its containers. */
    private Set<String> tags(TestIdentifier node) {
        Set<String> tags = new TreeSet<>();
        for (Optional<TestIdentifier> at = Optional.of(node); at.isPresent(); at = plan.getParent(at.get())) {
            for (TestTag tag : at.get().getTags()) {
                if (tag.getName().startsWith(TAG_PREFIX)) {
                    tags.add(tag.getName());
                }
            }
        }
        return tags;
    }

    private void record(String status, TestIdentifier test) {
        if (out == null) {
            return;
        }
        String source = test.getSource().map(GauntletRiskListener::describe).orElse(test.getUniqueId());
        try {
            out.write(String.join("\t", status, String.join(",", tags(test)), flat(source),
                    flat(test.getDisplayName())));
            out.newLine();
            out.flush();
        } catch (IOException e) {
            throw new UncheckedIOException("gauntlet: cannot write the records of the risk-* tests", e);
        }
    }

    private static String describe(TestSource source) {
        if (source instanceof MethodSource method) {
            return method.getClassName() + "#" + method.getMethodName();
        }
        if (source instanceof ClassSource type) {
            return type.getClassName();
        }
        if (source instanceof FileSource file) {
            return fromProject(file.getFile().toPath()) + line(file.getPosition());
        }
        if (source instanceof ClasspathResourceSource resource) {
            return resource.getClasspathResourceName() + line(resource.getPosition());
        }
        return source.toString();
    }

    /**
     * A file of the project by its path from the project directory, the working directory of the Gradle test JVM: the
     * census table goes into the PR description, where the runner's absolute path says nothing.
     */
    private static String fromProject(Path file) {
        Path project = Path.of("").toAbsolutePath();
        Path path = file.toAbsolutePath().normalize();
        return (path.startsWith(project) ? project.relativize(path) : path).toString().replace('\\', '/');
    }

    private static String line(Optional<FilePosition> position) {
        return position.map(p -> ":" + p.getLine()).orElse("");
    }

    private static String flat(String text) {
        return text.replace('\t', ' ').replace('\r', ' ').replace('\n', ' ');
    }
}
