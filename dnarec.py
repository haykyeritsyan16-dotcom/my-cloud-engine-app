"""Plain advice for each kind of mistake: what it means, books, videos (what to search), and exercises (many are inside the app)."""
REC = {
    "tactics": {
        "meaning": "You leave a piece hanging or miss a tactic that the engine sees at once. This is usually a checking problem, not a knowledge problem.",
        "books": ["Jacob Aagaard: Grandmaster Preparation – Calculation", "Smith & Tikkanen: The Woodpecker Method (repeat the same tactics fast, many rounds)", "Romain Edouard: Chess Calculation Training"],
        "videos": ["Search: “Aagaard calculation”, “candidate moves Kotov”", "Daniel Naroditsky: speedrun / master class series (watch how a strong player checks threats every move)"],
        "do": ["Before every move say out loud: what does his last move threaten, and what can he capture or check next?", "Train here: Puzzles → my mistakes → only this type (button below)", "10 tactical puzzles every day, 15 minutes, same set repeated (Woodpecker style)"],
    },
    "attack": {
        "meaning": "You had a check, a mating idea or a king attack and played a quiet move instead. Usually you do not look at forcing moves first.",
        "books": ["Rudolf Vukovic: The Art of Attack in Chess", "Jacob Aagaard: Attacking Manual 1 and 2", "Tal: The Life and Games of Mikhail Tal"],
        "videos": ["Search: “Tal attack analysis”, “Aagaard attacking manual”", "Daniel King: PowerPlay series (ChessBase) – attacking games"],
        "do": ["List checks, captures and threats first (CCT) before any quiet move, every move", "Train here: only this type", "Play through 1 Tal or Kasparov attacking game per week and guess the moves"],
    },
    "endgame": {
        "meaning": "Mistakes with few pieces left. Endgames are won by exact technique and by knowing the standard positions.",
        "books": ["Mark Dvoretsky: Endgame Manual", "Karsten Müller: Fundamental Chess Endings", "Yuri Shereshevsky: Endgame Strategy"],
        "videos": ["Search: “Dvoretsky endgame”, “rook endgames Müller”", "Chessable: Endgame courses (Müller, Dvoretsky) – good for repetition"],
        "do": ["Rook endgames first: Lucena, Philidor, Vancura, active rook. 15 minutes a day", "Sparring: play the saved endgames against the engine from the same position", "After every classical game with an endgame, check it with the engine"],
    },
    "convert": {
        "meaning": "You were better and let it slip with a quiet inaccuracy. It means that technique is not smooth: pieces are not traded, counterplay is not stopped.",
        "books": ["Dvoretsky & Yusupov: Technique for the Tournament Player", "Shereshevsky: Endgame Strategy", "Mihail Marin: Learn from the Legends (model technique)"],
        "videos": ["Search: “how to convert an advantage Dvoretsky”, “prophylaxis Karpov Petrosian”"],
        "do": ["When better, ask: what is his best plan? and stop it first (prophylaxis)", "Sparring → Keep the advantage / Winning positions (already in the app)", "Trade the pieces that defend him; keep the ones that attack"],
    },
    "defend": {
        "meaning": "You were worse and made it worse. Defending needs patience and exact calculation, not hope.",
        "books": ["Jacob Aagaard: Grandmaster Preparation – Attack & Defence", "Andrew Soltis: The Art of Defense in Chess", "Karsten Müller / Dvoretsky endgames for the fortress ideas"],
        "videos": ["Search: “Carlsen defence”, “Karpov defence technique”, “Aagaard defence”"],
        "do": ["When worse: find his threats, trade his best piece, look for counter-chances (do not just wait)", "Sparring → Hold positions (already in the app)", "Train here: only this type"],
    },
    "positional": {
        "meaning": "Quiet positions with no tactics: the move did not fit the plan, the structure or the piece placement.",
        "books": ["Jacob Aagaard: Grandmaster Preparation – Positional Play", "Hellsten: Mastering Chess Strategy", "Watson: Secrets of Modern Chess Strategy", "Nimzowitsch: My System"],
        "videos": ["Search: “prophylaxis Karpov”, “pawn structures Hellsten”", "Daniel Naroditsky: master class / game reviews of positional games"],
        "do": ["Each move, ask: where is my worst piece? what does he want to play?", "Guess-the-move: replay Karpov, Petrosian, Carlsen games and compare each move with yours", "Train here: only this type"],
    },
    "time": {
        "meaning": "Many mistakes come when the clock is low. The cause is time use, not chess knowledge.",
        "books": ["Rowson: The Seven Deadly Chess Sins", "Kotov: Think Like a Grandmaster (candidate moves, no repeating the same analysis)"],
        "videos": ["Search: “time management chess Rowson”, “Kotov candidate moves”"],
        "do": ["Set a time budget: 25% of the clock until move 15, then spend long only on critical moves", "If a move is forced or obvious, play it in under 20 seconds", "Practice with 15+10 rapid games and look at the clock chart in My games"],
    },
}
