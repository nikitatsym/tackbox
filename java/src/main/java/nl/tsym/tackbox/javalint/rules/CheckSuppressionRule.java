package nl.tsym.tackbox.javalint.rules;

import com.github.javaparser.Position;
import com.github.javaparser.ast.CompilationUnit;
import com.github.javaparser.ast.Node;
import com.github.javaparser.ast.comments.Comment;
import com.github.javaparser.ast.comments.LineComment;
import com.github.javaparser.ast.expr.AnnotationExpr;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import java.util.Set;
import java.util.regex.Pattern;
import nl.tsym.tackbox.javalint.Finding;
import nl.tsym.tackbox.javalint.Marker;
import nl.tsym.tackbox.javalint.MarkerIndex;

public final class CheckSuppressionRule {
    private static final String ID = "JV015";
    private static final String MESSAGE = ID + ": remove the directive or approve a check-skip marker above its line";
    private static final Set<String> ANNOTATIONS = Set.of("SuppressWarnings", "SuppressFBWarnings", "SuppressLint");
    private static final Pattern DIRECTIVE = Pattern.compile(
            "^\\s*noinspection\\b|NOSONAR|NOPMD|CHECKSTYLE\\s*:\\s*OFF|ast-grep-ignore"
                    + "|(?i)\\b(?:nosem(?:grep)?|noopengrep)\\b");

    public List<Finding> check(String file, CompilationUnit cu) {
        List<Node> nodes = new ArrayList<>(cu.getAllComments());
        cu.walk(AnnotationExpr.class, ann -> {
            if (ANNOTATIONS.contains(ann.getName().getIdentifier())) nodes.add(ann);
        });
        nodes.sort(Comparator.comparing(node -> node.getBegin().orElseThrow()));
        List<Finding> out = new ArrayList<>();
        Marker marker = null;
        int end = 0;
        for (Node node : nodes) {
            Position p = node.getBegin().orElseThrow();
            if (p.line != end + 1) marker = null;
            if (node instanceof Comment comment && !DIRECTIVE.matcher(comment.getContent()).find()) {
                if (comment instanceof LineComment line && MarkerIndex.isStandalone(line)) {
                    if (Marker.kindOf(line.getContent()) == Marker.Kind.CHECK_SKIP) {
                        marker = Marker.parse(line.getContent(), p.line);
                    }
                    end = p.line;
                } else {
                    marker = null;
                }
                continue;
            }
            out.add(new Finding(ID, file, p.line, p.column, p.line, p.column, MESSAGE, marker));
            marker = null;
        }
        return out;
    }
}
