package gauntlet.census;

import java.io.IOException;
import java.io.OutputStreamWriter;
import java.io.Writer;
import java.lang.management.ManagementFactory;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.nio.file.StandardOpenOption;
import java.util.ArrayDeque;
import java.util.Deque;
import org.junit.platform.engine.TestExecutionResult;
import org.junit.platform.engine.TestSource;
import org.junit.platform.engine.support.descriptor.ClassSource;
import org.junit.platform.engine.support.descriptor.MethodSource;
import org.junit.platform.launcher.TestExecutionListener;
import org.junit.platform.launcher.TestIdentifier;
import org.junit.platform.launcher.TestPlan;

/**
 * Records what the test task test or archTest ran, for testCensus (gauntlet/tools/TestCensus.java): the test plan
 * and the outcome of each of its nodes. The kit puts it on the classpath of those two tasks only; the launcher finds
 * it through ServiceLoader (META-INF/services/org.junit.platform.launcher.TestExecutionListener). Without the system
 * property gauntlet.census.dir - the task's channel - it records nothing.
 *
 * <p>Each test JVM writes jvm-&lt;org.gradle.test.worker&gt;.txt, a line per record, fields separated by tabs (a
 * backslash, a tab, a line feed and a carriage return in a field escaped as \\, \t, \n, \r):
 * <pre>
 *   START    task path   JUnit Platform version   worker
 *   PLAN     kind   unique id   parent id   source       every node of the test plan, roots first
 *   DYNAMIC  kind   unique id   parent id   source       a node registered while the plan runs
 *   SKIPPED  unique id   reason
 *   FINISHED unique id   SUCCESSFUL | FAILED | ABORTED   the exception, if any
 *   END                                                 the test plan finished
 *   BROKEN   what failed                                the listener itself failed: nothing it wrote counts
 * </pre>
 * The kind is T (test), C (container) or CT; the source is "M class#method(parameter types)", "C class", "O" and the
 * source otherwise, or "-". Java 8 code built by the project's own compiler: a project's tests may run on Java 8.
 * The listener never throws: an exception of its own would be the launcher's to report, and the census reads a
 * listener that failed as a broken record instead.
 */
public final class GauntletCensusListener implements TestExecutionListener {
    static final String DIR = "gauntlet.census.dir";
    static final String TASK = "gauntlet.census.task";

    private Writer out;
    private Throwable broken;

    @Override
    public synchronized void testPlanExecutionStarted(TestPlan plan) {
        String dir = System.getProperty(DIR);
        if (dir == null || out != null) {
            return;
        }
        try {
            String worker = System.getProperty("org.gradle.test.worker");
            if (worker == null) {
                worker = ManagementFactory.getRuntimeMXBean().getName().replaceAll("@.*", "");
            }
            Path file = Paths.get(dir).resolve("jvm-" + worker + ".txt");
            Files.createDirectories(file.getParent());
            out = new OutputStreamWriter(Files.newOutputStream(file, StandardOpenOption.CREATE, StandardOpenOption.APPEND),
                    StandardCharsets.UTF_8);
            String version = TestPlan.class.getPackage().getImplementationVersion();
            write("START", String.valueOf(System.getProperty(TASK)), version == null ? "?" : version, worker);
            Deque<TestIdentifier> queue = new ArrayDeque<>(plan.getRoots());
            while (!queue.isEmpty()) {
                TestIdentifier node = queue.poll();
                node("PLAN", node);
                queue.addAll(plan.getChildren(node));
            }
        } catch (IOException | RuntimeException e) {
            broken = e;
        }
    }

    @Override
    public synchronized void dynamicTestRegistered(TestIdentifier node) {
        node("DYNAMIC", node);
    }

    @Override
    public synchronized void executionSkipped(TestIdentifier node, String reason) {
        write("SKIPPED", node.getUniqueId(), String.valueOf(reason));
    }

    @Override
    public synchronized void executionFinished(TestIdentifier node, TestExecutionResult result) {
        Throwable thrown = result.getThrowable().orElse(null);
        write("FINISHED", node.getUniqueId(), result.getStatus().name(),
                thrown == null ? "-" : thrown.getClass().getName() + ": " + thrown.getMessage());
    }

    @Override
    public synchronized void testPlanExecutionFinished(TestPlan plan) {
        if (out == null) {
            return;
        }
        if (broken == null) {
            write("END");
        }
        if (broken != null) {
            write("BROKEN", String.valueOf(broken));
        }
        try {
            out.close();
        } catch (IOException e) {
            // nothing more can be written: without the END line the census reads the record as cut off
        }
        out = null;
    }

    private void node(String record, TestIdentifier node) {
        write(record, node.isContainer() ? (node.isTest() ? "CT" : "C") : "T", node.getUniqueId(),
                node.getParentId().orElse(""), source(node.getSource().orElse(null)));
    }

    private static String source(TestSource source) {
        if (source instanceof MethodSource) {
            MethodSource m = (MethodSource) source;
            return "M " + m.getClassName() + "#" + m.getMethodName() + "(" + m.getMethodParameterTypes() + ")";
        }
        if (source instanceof ClassSource) {
            return "C " + ((ClassSource) source).getClassName();
        }
        return source == null ? "-" : "O " + source;
    }

    private void write(String... fields) {
        if (out == null || broken != null && !"BROKEN".equals(fields[0])) {
            return;
        }
        try {
            StringBuilder line = new StringBuilder();
            for (String field : fields) {
                if (line.length() > 0) {
                    line.append('\t');
                }
                line.append(field.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r"));
            }
            out.write(line.append('\n').toString());
        } catch (IOException | RuntimeException e) {
            broken = e;
        }
    }
}
