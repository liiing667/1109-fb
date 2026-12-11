Feature: Read tracked changes without losing revision evidence
  In order to audit a Word document that still has pending insertions, deletions and moves
  As a developer using python-docx
  I need to reconcile the final text, the original text and the changed fragments,
     and produce accepted/rejected working copies without stripping the source marks


  Scenario: Paragraph exposes final, original and historical fragment text separately
    Given a document containing tracked changes
    When I inspect its first paragraph
    Then the legacy paragraph text excludes revision-shaded runs
     And the final text includes inserted and moved-to content but excludes deletions
     And the original text includes deleted and moved-from content but excludes insertions
     And the revision text lists every shaded fragment in document order


  Scenario: A moved fragment is not mistaken for final body text
    Given a document containing tracked changes
    When I inspect the revisions of its first paragraph
    Then the move-from and move-to revisions share the same revision id
     And one revision is a deletion-side move and the other is an insertion-side move


  Scenario: Table row and column changes use the same editing convention
    Given a document containing tracked changes
    When I inspect its table
    Then the inserted row reports an insertion revision with author and id
     And the changed column reports a grid-change revision with author and id
     And a cell containing run revisions exposes final and original text


  Scenario: An accepted working copy keeps final text and drops revision marks
    Given a document containing tracked changes
    When I produce an accepted working copy
    Then the working-copy paragraph text equals the final text
     And the working copy contains no revision marks
     And the source document still retains its revision marks


  Scenario: A rejected working copy restores original text and drops revision marks
    Given a document containing tracked changes
    When I produce a rejected working copy
    Then the working-copy paragraph text equals the original text
     And the inserted table row is removed from the working copy
     And the source document still retains its revision marks


  Scenario: Two independent reads of the source document agree
    Given a document containing tracked changes
    When I open the document a second time
    Then the final and original text views are identical across both reads
